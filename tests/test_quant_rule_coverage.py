"""Check role-equivalent layer policies across quant presets and boundaries."""
import ast
import json
from pathlib import Path
import re
import shlex
import sys
import unittest
from unittest.mock import Mock, patch

SCRIPTS = Path(__file__).resolve().parents[1] / 'model-converter'


def load_policy():
    tree = ast.parse((SCRIPTS / 'tensor_list_builder.py').read_text())
    names = {'iq_ladder', 'k1_ladder', 'k_ladder', 'iq_overflow_ladder', 'quant_substitutions',
             'QUANT_MODES', 'MIXED_QUANT_MODES'}
    nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) or
             (isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id in names for t in n.targets))]
    namespace = dict(json=json, re=re, shlex=shlex, Path=Path, __file__=str(SCRIPTS / 'tensor_list_builder.py'))
    exec(compile(ast.Module(body=nodes, type_ignores=[]), 'tensor_list_builder.py', 'exec'), namespace)
    return namespace


class QuantRuleCoverageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.policy = load_policy()
        cls.rules = json.loads((SCRIPTS / 'quant_rules.json').read_text())['rules']
        cls.bases = sorted({base for r in cls.rules for base in r.get('base_type', [])})

    def tier(self, name, base, order=5, moe=True):
        return self.policy['determine_quant_tier']('BF16', base, 'blk.4.' + name,
                                                  moe, order, self.rules)

    def test_role_aliases_inherit_existing_bumps(self):
        pairs = [
            ('ffn_gate_up_exps', 'ffn_gate_exps'),
            ('ffn_gate_chexps', 'ffn_gate_exps'),
            ('ffn_up_chexps', 'ffn_up_exps'),
            ('ffn_down_chexps', 'ffn_down_exps'),
            ('attn_qkv_gate', 'attn_qkv'),
            ('attn_gate', 'attn_qkv'),
            ('shortconv.in_proj', 'ssm_in'),
            ('shortconv.out_proj', 'ssm_out'),
            ('time_mix_key', 'attn_k'),
            ('time_mix_value', 'attn_v'),
            ('time_mix_output', 'attn_output'),
            ('time_mix_receptance', 'time_mix_value'),
            ('time_mix_gate', 'time_mix_value'),
            ('channel_mix_receptance', 'channel_mix_value'),
        ]
        for base in self.bases:
            for order in (0, 1, 2, 5, 8, 9, 10):
                for moe in (False, True):
                    for new, old in pairs:
                        # NVFP4 deliberately keeps specialized attention at Q8_0.
                        if base == 'NVFP4' and new in {
                            'attn_qkv_gate', 'attn_gate', 'time_mix_key', 'time_mix_value', 'time_mix_output'
                        }:
                            continue
                        with self.subTest(base=base, order=order, moe=moe, layer=new):
                            actual, expected = self.tier(new, base, order, moe), self.tier(old, base, order, moe)
                            self.assertEqual((actual[0], actual[2]), (expected[0], expected[2]))

    def test_nvfp4_attention_selection_and_exclusions(self):
        for moe in (False, True):
            for name in ('attn_q', 'attn_k', 'attn_v', 'attn_qkv', 'attn_output'):
                with self.subTest(name=name, moe=moe):
                    self.assertEqual(self.tier(name, 'NVFP4', moe=moe)[0], 'NVFP4')
            for name in ('attn_q_a', 'attn_q_b', 'attn_k_b', 'attn_v_b',
                         'attn_kv_a_mqa', 'attn_qkv_gate', 'attn_gate',
                         'time_mix_key', 'time_mix_value', 'time_mix_output',
                         'ssm_in', 'ssm_out', 'token_embd', 'output'):
                with self.subTest(name=name, moe=moe):
                    self.assertEqual(self.tier(name, 'NVFP4', moe=moe)[0], 'Q8_0')

    def test_concrete_edge_and_middle_values(self):
        cases = [
            ('Q1_0', 'ffn_gate_up_exps', 0, 'IQ1_M'),
            ('IQ2_XS', 'ffn_gate_up_exps', 0, 'IQ3_XXS'),
            ('IQ3_S', 'ffn_down_chexps', 0, 'IQ4_XS'),
            ('Q2_K', 'ffn_gate_up_exps', 0, 'Q3_K'),
            ('Q4_K', 'ffn_gate_up_exps', 0, 'Q5_K'),
            ('Q4_K', 'ffn_gate_up_exps', 5, 'Q4_K'),
            ('Q5_K', 'ffn_down_chexps', 0, 'Q6_K'),
            ('NVFP4', 'ffn_gate_up_exps', 5, 'NVFP4'),
        ]
        for base, name, order, expected in cases:
            with self.subTest(base=base, name=name, order=order):
                self.assertEqual(self.tier(name, base, order)[0], expected)

    def test_sensitive_controls_use_q8_across_quantized_presets(self):
        controls = next(r for r in self.rules if r.get('force_type') == 'Q8_0')
        for base in controls['base_type']:
            for layer in controls['layer_name']:
                with self.subTest(base=base, layer=layer):
                    kind, _, emit = self.tier(layer.lstrip('*'), base)
                    self.assertEqual(kind, 'Q8_0')
                    self.assertTrue(emit)
        for path in SCRIPTS.glob('quant_configs*.json'):
            for config in json.loads(path.read_text()):
                base = config['type']
                if base not in {'BF16', 'F16', 'F32', 'MXFP4_MOE'}:
                    self.assertIn(base, controls['base_type'])

    def test_full_precision_and_f32_exceptions(self):
        apply = self.policy['apply_precision_override_rule']
        for override in ('BF16', 'F16'):
            for name in ('time_mix_receptance', 'time_mix_gate', 'channel_mix_receptance'):
                kind, _, emit = apply('blk.4.' + name, 'Q4_K', '', False,
                                     self.rules, override, is_moe=False, layer_order=5)
                self.assertEqual(kind, override)
                self.assertTrue(emit)
            kind, _, emit = apply('blk.4.ssm_dt', 'Q8_0', '', True,
                                 self.rules, override, is_moe=True, layer_order=5)
            self.assertEqual(kind, override)
            self.assertTrue(emit)
        for override in (None, 'BF16', 'F16'):
            kind, _, emit = apply('blk.4.ssm_beta_alpha', 'Q8_0', '', True,
                                 self.rules, override, is_moe=True, layer_order=5)
            self.assertEqual(kind, 'F32')
            self.assertTrue(emit)

    def test_generated_patterns_do_not_select_neighbors(self):
        namespace = load_policy()
        namespace['get_current_quant_types'] = lambda _: ({
            'blk.0.ffn_gate': 'BF16', 'blk.0.ffn_gate_inp_shexp': 'BF16',
            'blk.1.ffn_gate_up_exps': 'BF16', 'blk.1.ffn_gate_chexps': 'BF16',
        }, 1, {})
        for base in ('NVFP4', 'Q2_K', 'IQ3_S', 'Q4_0', 'Q8_0'):
            args = shlex.split(namespace['process_quantization']('unused', str(SCRIPTS / 'quant_rules.json'), base, True))
            patterns = [args[i + 1].rsplit('=', 1) for i in range(0, len(args), 2)]
            router = [kind for pattern, kind in patterns if re.search(pattern, 'blk.0.ffn_gate_inp_shexp.weight')]
            self.assertEqual(router, ['Q8_0'])
            self.assertFalse(any(re.search(pattern, 'blkX0Xffn_gate.weight') for pattern, _ in patterns))

    def test_native_mxfp4_policy_remains_delegated(self):
        self.assertTrue(self.policy['uses_native_llama_tensor_mixing']('MXFP4_MOE'))

    def test_low_bit_preset_preserves_small_unknown_attention_weights(self):
        namespace = load_policy()
        shapes = {
            'blk.12.attn_rel': (2304, 384),
            'blk.12.attn_sink_proj': (2304, 24),
            'blk.12.attn_k': (2304, 24),
            'blk.12.attn_unknown_large': (1000, 1000),
            'blk.12.attn_unknown_vector': (128,),
            'blk.12.attn_unknown_3d': (64, 64, 2),
            'blk.12.ffn_unknown': (64, 64),
            'blk.12.attn_existing_quant': (64, 64),
        }
        source = dict.fromkeys(shapes, 'BF16 (30)')
        source['blk.12.attn_sink_proj'] = 'F16 (1)'
        source['blk.12.attn_existing_quant'] = 'Q8_0 (8)'
        namespace['get_current_quant_types'] = lambda _: (source, 23, shapes)
        process = namespace['process_quantization']
        rules = str(SCRIPTS / 'quant_rules.json')
        native = {'blk.12.attn_rel.weight': 'iq2_xs', 'blk.12.attn_sink_proj.weight': 'iq2_xs'}

        args = shlex.split(process('unused', rules, 'IQ2_XS', True, native_types=native))
        self.assertEqual(args, [
            '--tensor-type', r'^blk\.12\.attn_rel(?:\.weight)?$=BF16',
            '--tensor-type', r'^blk\.12\.attn_sink_proj(?:\.weight)?$=F16',
        ])
        self.assertEqual(process('unused', rules, 'Q8_0', True), '')

    def test_native_precision_is_a_floor_for_protective_bumps(self):
        namespace = load_policy()
        namespace['get_current_quant_types'] = lambda _: ({
            'blk.0.ffn_down': 'BF16', 'blk.0.ffn_up': 'BF16',
            'blk.4.ffn_down': 'BF16', 'blk.0.attn_gate': 'BF16',
            'blk.0.ssm_beta_alpha': 'BF16',
        }, 23, {})
        native = {'blk.0.ffn_down.weight': 'q6_K', 'blk.0.ffn_up.weight': 'q4_K',
                  'blk.4.ffn_down.weight': 'q6_K', 'blk.0.attn_gate.weight': 'q4_K',
                  'blk.0.ssm_beta_alpha.weight': 'f16'}
        args = shlex.split(namespace['process_quantization'](
            'unused', str(SCRIPTS / 'quant_rules.json'), 'Q4_K', native_types=native))
        patterns = [args[i + 1].rsplit('=', 1) for i in range(0, len(args), 2)]
        def selected(name):
            return [kind for pattern, kind in patterns if re.search(pattern, name + '.weight')]
        self.assertEqual(selected('blk.0.ffn_down'), [])  # Native Q6_K survives.
        self.assertEqual(selected('blk.4.ffn_down'), [])
        self.assertEqual(selected('blk.0.ffn_up'), ['Q5_K'])  # Actual uplift retained.
        self.assertEqual(selected('blk.0.attn_gate'), ['Q5_K'])
        self.assertEqual(selected('blk.0.ssm_beta_alpha'), ['F32'])
        exceeds = namespace['protective_bump_exceeds_native']
        self.assertFalse(exceeds('Q5_K', 'Q6_K'))
        self.assertFalse(exceeds('Q5_K', 'unknown_future_type'))
        self.assertFalse(exceeds('IQ4_NL', 'Q4_K'))
        self.assertTrue(exceeds('Q6_K', 'IQ4_XS'))


    def test_moe_mixed_assigns_types_by_role_and_row_width(self):
        namespace = load_policy()
        shapes = {
            'blk.0.attn_qkv': (2560, 10240),
            'blk.0.attn_gate': (2560, 6144),
            'blk.0.attn_sink_proj': (2304, 24),
            'blk.0.ffn_gate_exps': (2560, 640, 512),
            'blk.0.ffn_down_exps': (640, 2560, 512),
            'blk.0.ffn_down_shexp': (640, 2560),
            'blk.0.ple_key': (2560, 10240),
            'blk.1.ffn_gate_up_exps': (2304, 2304, 128),
            'blk.1.ffn_down_exps': (1152, 2304, 128),
        }
        source = dict.fromkeys(shapes, 'BF16 (30)')
        namespace['get_current_quant_types'] = lambda _: (source, 23, shapes)
        process = namespace['process_quantization']
        rules = str(SCRIPTS / 'quant_rules.json')
        native = {name + '.weight': 'iq2_xxs' for name in shapes}
        native['blk.0.attn_qkv.weight'] = 'q6_K'
        args = shlex.split(process('unused', rules, 'IQ1_M', True,
                                   native_types=native, quant_mode='moe-mixed'))
        selected = dict(arg.rsplit('=', 1) for arg in args[1::2])
        expected = {
            'blk.0.attn_gate': 'Q6_K',
            'blk.0.attn_sink_proj': 'BF16',
            'blk.0.ffn_gate_exps': 'IQ2_XS',
            'blk.0.ffn_down_exps': 'IQ4_NL',
            'blk.0.ffn_down_shexp': 'Q8_0',
            'blk.0.ple_key': 'BF16',
            'blk.1.ffn_gate_up_exps': 'IQ2_XS',
            'blk.1.ffn_down_exps': 'IQ4_NL',
        }
        self.assertEqual(selected, {
            '^' + re.escape(name) + r'(?:\.weight)?$': kind for name, kind in expected.items()
        })
        self.assertEqual(process('unused', rules, 'Q8_0', True, quant_mode='moe-mixed'),
                         process('unused', rules, 'Q8_0', True))
        with self.assertRaisesRegex(ValueError, 'requires a Mixture of Experts'):
            process('unused', rules, 'IQ1_M', quant_mode='moe-mixed')
        source['blk.0.ffn_down_exps.scale'] = 'F32 (0)'
        with self.assertRaisesRegex(ValueError, 'no separate scales'):
            process('unused', rules, 'IQ1_M', True, quant_mode='moe-mixed')

    def test_mixed_v2_mode_selects_its_own_rule_files(self):
        namespace = load_policy()
        shapes = {
            f'blk.{block}.{role}': shape
            for block in (0, 12, 23)
            for role, shape in (
                ('ffn_gate_exps', (2304, 640, 128)),
                ('ffn_down_shexp', (640, 2304)),
                ('attn_qkv_gate', (2304, 2304)),
                ('attn_q', (2304, 3072)),
                ('ssm_out', (2304, 2304)),
            )
        }
        shapes.update({'ffn_gate_inp_shexp': (2304, 640), 'ssm_beta_alpha': (128,)})
        namespace['get_current_quant_types'] = lambda _: (
            dict.fromkeys(shapes, 'BF16 (30)'), 23, shapes)
        rules = str(SCRIPTS / 'quant_rules.json')

        def plan(mode):
            args = shlex.split(namespace['process_quantization'](
                'unused', rules, 'IQ2_XS', True, quant_mode=mode))
            return dict(arg.rsplit('=', 1) for arg in args[1::2])

        def kind(selected, name):
            return selected['^' + re.escape(name) + r'(?:\.weight)?$']

        mixed_v2 = plan('mixed-v2')
        self.assertEqual(kind(mixed_v2, 'ffn_gate_inp_shexp'), 'F32')
        self.assertEqual(kind(mixed_v2, 'ssm_beta_alpha'), 'Q8_0')
        self.assertEqual(kind(mixed_v2, 'blk.0.ffn_gate_exps'), 'IQ3_XXS')
        self.assertEqual(kind(mixed_v2, 'blk.12.ffn_gate_exps'), 'IQ2_XS')
        self.assertEqual(kind(mixed_v2, 'blk.0.ffn_down_shexp'), 'Q8_0')
        self.assertEqual(kind(mixed_v2, 'blk.0.attn_qkv_gate'), 'Q5_K')
        self.assertEqual(kind(mixed_v2, 'blk.0.attn_q'), 'Q6_K')

        mixed = plan('moe-mixed')
        self.assertEqual(kind(mixed, 'ffn_gate_inp_shexp'), 'Q8_0')
        self.assertEqual(kind(mixed, 'ssm_beta_alpha'), 'F32')
        self.assertEqual(kind(plan('normal'), 'ffn_gate_inp_shexp'), 'Q8_0')

    def test_moe_mixed_keeps_both_ends_higher_with_fused_narrow_experts(self):
        namespace = load_policy()
        roles = {
            'ffn_down_exps': (1152, 2304, 128),
            'ffn_gate_up_exps': (2304, 2304, 128),
            'attn_qkv': (2304, 2304),
            'ssm_out': (2304, 2304),
        }
        shapes = {f'blk.{block}.{role}': shape for block in range(24) for role, shape in roles.items()}
        namespace['get_current_quant_types'] = lambda _: (dict.fromkeys(shapes, 'BF16 (30)'), 23, shapes)
        rules = str(SCRIPTS / 'quant_rules.json')
        args = shlex.split(namespace['process_quantization'](
            'unused', rules, 'IQ3_XXS', True, quant_mode='moe-mixed'
        ))
        selected = dict(arg.rsplit('=', 1) for arg in args[1::2])

        def kind(block, role):
            return selected['^' + re.escape(f'blk.{block}.{role}') + r'(?:\.weight)?$']

        self.assertEqual(sum(kind(block, 'ffn_down_exps') == 'Q2_0' for block in range(24)), 6)
        for block in (0, 1, 2, 21, 22, 23):
            self.assertEqual(kind(block, 'ffn_down_exps'), 'IQ4_NL')
            self.assertEqual(kind(block, 'ffn_gate_up_exps'), 'IQ2_S')
            self.assertEqual(kind(block, 'attn_qkv'), 'Q6_K')
        self.assertEqual(kind(3, 'ffn_down_exps'), 'Q2_0')
        self.assertEqual(kind(3, 'ffn_gate_up_exps'), 'IQ2_XS')
        self.assertEqual(kind(3, 'attn_qkv'), 'Q5_K')
        self.assertEqual(kind(3, 'ssm_out'), 'Q8_0')

    def test_q1_and_ternary_presets_use_compatible_interior_experts_and_protect_attention(self):
        policy = load_policy()
        gate_widths = {3: 1152, 5: 64}
        shapes = {
            f'blk.{block}.{role}': shape
            for block in range(24)
            for role, shape in (('ffn_gate_up_exps', (gate_widths.get(block, 2304), 2304, 128)),
                                ('ffn_down_exps', (1152, 2304, 128)),
                                ('attn_q', (2304, 3072)))
        }
        policy['get_current_quant_types'] = lambda _: (dict.fromkeys(shapes, 'BF16'), 23, shapes)
        rules = str(SCRIPTS / 'quant_rules.json')
        for preset, incompatible in (('Q1_0', {5}), ('TQ1_0', {3, 5}), ('TQ2_0', {3, 5})):
            with self.subTest(preset=preset):
                native = {name + '.weight': preset.lower() for name in shapes}
                args = policy['process_quantization'](
                    'unused', rules, preset, True, quant_mode='moe-mixed', native_types=native,
                )
                selected = dict(arg.rsplit('=', 1) for arg in shlex.split(args)[1::2])

                def kind(block, role):
                    return selected[rf'^blk\.{block}\.{role}(?:\.weight)?$']

                self.assertEqual(
                    [block for block in range(24) if kind(block, 'ffn_gate_up_exps') == preset],
                    sorted(set(range(3, 21)) - incompatible),
                )
                for block in incompatible:
                    self.assertEqual(kind(block, 'ffn_gate_up_exps'), 'Q2_0')
                self.assertEqual(kind(0, 'ffn_down_exps'), 'IQ4_NL')
                self.assertEqual(kind(10, 'ffn_down_exps'), 'Q2_0')
                self.assertEqual(kind(0, 'attn_q'), 'Q6_K')
                self.assertEqual(kind(10, 'attn_q'), 'Q5_K')
                self.assertEqual(kind(23, 'attn_q'), 'Q6_K')

    def test_native_moe_preserves_aligned_experts_and_only_requantizes_scaled_inkling(self):
        policy = load_policy()
        weight_shapes = {
            f'blk.{block}.{role}': shape
            for block in (0, 3, 23)
            for role, shape in (('ffn_down_exps', (1152, 2304, 128)),
                                ('ffn_gate_up_exps', (2304, 2304, 128)))
        }
        scale_shapes = {name + '.scale': (128,) for name in weight_shapes}
        shapes = weight_shapes | scale_shapes
        types = dict.fromkeys(weight_shapes, 'NVFP4') | dict.fromkeys(scale_shapes, 'F32')
        metadata = Mock()
        rules = str(SCRIPTS / 'quant_rules.json')

        with patch.dict(sys.modules, {'native_moe_source': metadata}):
            def plan(architecture):
                metadata.native_source_metadata.return_value = (architecture, types, shapes)
                args = policy['process_quantization'](
                    'unused', rules, 'IQ3_XXS', True, quant_mode='moe-mixed', native_source=True,
                )
                return dict(arg.rsplit('=', 1) for arg in shlex.split(args)[1::2])

            expected = {
                'blk.0.ffn_gate_up_exps': 'IQ2_S',
                'blk.3.ffn_gate_up_exps': 'IQ2_XS',
                'blk.23.ffn_gate_up_exps': 'IQ2_S',
                'blk.0.ffn_down_exps': 'NVFP4',
                'blk.3.ffn_down_exps': 'Q2_0',
                'blk.23.ffn_down_exps': 'NVFP4',
            }
            self.assertEqual(plan('inkling2_loop'), {
                '^' + re.escape(name) + r'(?:\.weight)?$': kind for name, kind in expected.items()
            })
            self.assertEqual(set(plan('qwen3moe').values()), {'NVFP4'})
            del types['blk.0.ffn_down_exps.scale']
            with self.assertRaisesRegex(ValueError, 'requires an F32 weight scale'):
                plan('inkling2_loop')


if __name__ == '__main__':
    unittest.main()
