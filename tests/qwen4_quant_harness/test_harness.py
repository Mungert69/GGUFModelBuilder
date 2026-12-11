"""Regression checks for the Qwen4 quant comparison harness.

These tests are intentionally small: they score a few representative presets
against the cached inventories and assert that the candidate rules move the
plan closer to Unsloth than the production rules do.
"""
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

try:
    from simulate import Data, simulate
    HAVE_DEPS = True
except Exception:  # pragma: no cover - environment without numpy
    HAVE_DEPS = False

CANDIDATE_SHARED = HERE.parents[1] / 'model-converter' / 'quant_rules_mixed_v2.json'
CANDIDATE_MOE = HERE.parents[1] / 'model-converter' / 'quant_rules_moe_mixed_v2.json'
PRODUCTION_SHARED = HERE.parents[1] / 'model-converter' / 'quant_rules.json'
PRODUCTION_MOE = HERE.parents[1] / 'model-converter' / 'quant_rules_moe_mixed.json'
CANDIDATE_MODE = 'mixed-v2'
PRODUCTION_MODE = 'moe-mixed'


@unittest.skipUnless(HAVE_DEPS, 'harness dependencies are not installed')
class Qwen4HarnessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = Data()
        cls.presets = ['iq1_s', 'iq3_xxs', 'q4_k_m', 'q6_k_m']
        cls.candidate = simulate(CANDIDATE_SHARED, CANDIDATE_MOE,
                                 presets=cls.presets, modes=(CANDIDATE_MODE,),
                                 data=cls.data)
        cls.production = simulate(PRODUCTION_SHARED, PRODUCTION_MOE,
                                  presets=cls.presets, modes=(PRODUCTION_MODE,),
                                  data=cls.data)

    def test_candidate_has_no_errors(self):
        for key, value in self.candidate.items():
            self.assertNotIn('error', value, key)

    def test_candidate_reduces_type_differences(self):
        for preset in self.presets:
            cand = self.candidate[(preset, CANDIDATE_MODE)]
            prod = self.production[(preset, PRODUCTION_MODE)]
            self.assertLess(cand['n_diff'], prod['n_diff'], preset)

    def test_candidate_size_stays_near_unsloth(self):
        for preset in self.presets:
            ratio = self.candidate[(preset, CANDIDATE_MODE)]['size_ratio']
            self.assertGreater(ratio, 0.8, preset)
            self.assertLess(ratio, 1.2, preset)

    def test_candidate_keeps_control_tensors_high(self):
        result = self.candidate[('q4_k_m', CANDIDATE_MODE)]
        types = {name: ours for name, ours, _ in result['diffs']}
        # These should not appear as diffs at all at Q4_K_XL.
        for name in ('blk.20.ffn_gate_shexp.weight',
                     'blk.20.hc_attn_up.weight',
                     'blk.20.ssm_out.weight',
                     'blk.20.ssm_beta_alpha.weight'):
            self.assertNotIn(name, types)


if __name__ == '__main__':
    unittest.main()
