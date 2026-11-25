"""spy-maker.params.yaml: every sampled value present and positive (06 wires the open gate)."""
import os

import yaml

ROOT = os.path.join(os.path.dirname(__file__), "..")
KEYS = {"capital": ["base_usd"],
        "risk": ["max_opening_wear_usd", "max_batch_hold_sec", "vol_1m_bps", "basis_dev_bps"],
        "lifecycle": ["min_reprice_bps", "t_min_rest_sec"]}


def test_spy_params_are_all_set():
    with open(os.path.join(ROOT, "spy-maker.params.yaml")) as f:
        cfg = yaml.safe_load(f)
    assert {s: sorted(cfg[s]) for s in cfg} == {s: sorted(k) for s, k in KEYS.items()}
    for section, keys in KEYS.items():
        for k in keys:
            assert isinstance(cfg[section][k], (int, float)) and cfg[section][k] > 0, (section, k)


def test_example_config_matches_sampled_params_and_records_provenance():
    with open(os.path.join(ROOT, "spy-maker.params.yaml")) as f:
        params = yaml.safe_load(f)
    with open(os.path.join(ROOT, "spy-maker.example.yaml")) as f:
        example = yaml.safe_load(f)
    for section, keys in KEYS.items():
        for k in keys:
            assert example[section][k] == params[section][k], (section, k)
            if section != "capital":
                assert example["provenance"][k].strip(), k
