import json
import contextlib
import io
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1] / "automation"
PREF = runpy.run_path(str(ROOT / "sbin/mihomo-media-preference"))


def manifest():
    return {
        "measurement": {"enabled": True, "native_budget": True},
        "media_preference": {
            "enabled": True,
            "sample_bytes": 32768,
            "daily_byte_cap": 32 * 1048576,
            "profiles": {
                "Social": {"platform": "x"},
                "Streaming": {"platform": "youtube"},
                "Instagram": {"platform": "instagram"},
            },
        },
    }


def make_fixture(root):
    definitions = [
        {"name": "Slow", "type": "ss", "server": "slow.example", "port": 443,
         "cipher": "aes-128-gcm", "password": "fixture"},
        {"name": "Fast", "type": "ss", "server": "fast.example", "port": 443,
         "cipher": "aes-128-gcm", "password": "fixture"},
    ]
    config_path = root / "config.yaml"
    providers_dir = root / "providers"
    providers_dir.mkdir()
    config = {"proxies": definitions, "dns": {"default-nameserver": ["1.1.1.1"]},
              "proxy-providers": {}, "proxy-groups": []}
    providers, candidates = {}, {}
    for group in ("Social", "Streaming", "Instagram"):
        provider = "media-preference-" + group.lower()
        spec = {
            "type": "file", "path": f"./providers/{provider}.yaml",
            "payload": definitions,
            "health-check": {"enable": True, "url": "https://example.invalid/204",
                             "expected-status": 204, "timeout": 1000, "interval": 3600,
                             "lazy": False},
            "x-media-preference": {"group": group, "generation": group.lower().ljust(64, "0"),
                                   "candidates": ["Slow", "Fast"]},
        }
        providers[group] = spec
        config["proxy-providers"][provider] = spec
        config["proxy-groups"].append({"name": group, "type": "fallback", "use": [provider],
                                      "empty-fallback": "REJECT"})
        (providers_dir / f"{provider}.yaml").write_bytes(PREF["provider_payload"](definitions))
        candidates[group] = definitions
    config_path.write_text(yaml.safe_dump(config))
    return config_path, config, candidates, providers


def call_args(root, **overrides):
    args = dict(config=root / "config.yaml", preference_state=root / "state.json",
                prepare_state=root / "prepared-state.json", prepare_dir=root / "prepared",
                budget=root / "budget.json", lock_dir=root / "locks", mihomo=Path("/bin/true"),
                force=True, prepare=False, expire_only=False, check_ready=False,
                only_node=[], only_group=None)
    args.update(overrides)
    return SimpleNamespace(**args)


class Runtime:
    def __init__(self, config, root):
        self.config, self.root, self.calls = config, root, []
        self.order = {name: ["Slow", "Fast"] for name in ("Social", "Streaming", "Instagram")}

    def __call__(self, _config, path, method="GET"):
        self.calls.append((method, path))
        if path.startswith("/providers/proxies/"):
            name = path.rsplit("/", 1)[-1]
            spec = self.config["proxy-providers"][name]
            group = spec["x-media-preference"]["group"]
            file = self.root / spec["path"][2:]
            if method == "PUT":
                self.order[group] = [p["name"] for p in yaml.safe_load(file.read_text())["proxies"]]
                return {}
            return {"proxies": [{"name": n} for n in self.order[group]]}
        group = path.rsplit("/", 1)[-1]
        return {"type": "Fallback", "all": self.order[group], "now": self.order[group][0],
                "emptyFallback": "REJECT", "fixed": ""}


class MediaPreferenceTests(unittest.TestCase):
    def test_guard_cli_persists_two_comparisons_before_reordering(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            config_path = root / "config.yaml"
            manifest_path = root / "capabilities.yaml"
            policy = manifest()
            definitions = [
                {"name": "Slow", "type": "ss", "server": "slow.example", "port": 443,
                 "cipher": "aes-128-gcm", "password": "fixture"},
                {"name": "Fast", "type": "ss", "server": "fast.example", "port": 443,
                 "cipher": "aes-128-gcm", "password": "fixture"},
            ]
            config = {"proxies": definitions, "proxy-providers": {}, "proxy-groups": [],
                      "dns": {"default-nameserver": ["1.1.1.1"]}}
            for group in ("Social", "Streaming", "Instagram"):
                config["proxy-groups"].append({"name": group, "type": "fallback",
                    "proxies": ["Slow", "Fast"], "url": "https://www.gstatic.com/generate_204",
                    "expected-status": 204, "timeout": 1000, "interval": 3600, "lazy": False})
            media = runpy.run_path(str(ROOT / "sbin/mihomo-media-policy"))
            media["configure_preference"](config, policy)
            config_path.write_text(yaml.safe_dump(config))
            manifest_path.write_text(yaml.safe_dump(policy))

            class CliRuntime:
                def __init__(self):
                    self.order = {group: ["Slow", "Fast"]
                                  for group in ("Social", "Streaming", "Instagram")}
                    self.calls = []

                def __call__(self, current_config, path, method="GET"):
                    self.calls.append((method, path))
                    if path.startswith("/providers/proxies/"):
                        name = path.rsplit("/", 1)[-1]
                        spec = current_config["proxy-providers"][name]
                        group = spec["x-media-preference"]["group"]
                        provider_path = root / spec["path"][2:]
                        if method == "PUT":
                            self.order[group] = [node["name"] for node in
                                                 yaml.safe_load(provider_path.read_text())["proxies"]]
                        return {"proxies": [{"name": n} for n in self.order[group]]}
                    group = path.rsplit("/", 1)[-1]
                    return {"type": "Fallback", "all": self.order[group],
                            "now": self.order[group][0], "emptyFallback": "REJECT", "fixed": ""}

            runtime = CliRuntime()

            def probe(_binary, name, _names, _definitions, _url, sample_bytes, _timeout, _dns,
                      sample_function=None, **_kwargs):
                proxy_url = "http://127.0.0.1:1111" if name == "Slow" else "http://127.0.0.1:2222"
                fetched = sample_function(proxy_url, None, sample_bytes, 9e9)
                return {**fetched, "name": name, "fingerprint": "omitted"}

            cli = runpy.run_path(str(ROOT / "sbin/mihomo-media-guard"))
            globals_ = cli["main"].__globals__
            globals_["request"] = runtime
            globals_["SAMPLER"] = {"probe_candidate": probe}
            globals_["MEDIA_SAMPLES"] = {
                "MAX_REQUESTS": {"x": 3, "instagram": 4, "youtube": 5},
                "resolve_sample": lambda platform, *_: {"url": "https://video.twimg.com/fixed.mp4",
                                                        "sample_id": platform + ":fixed"},
                "fetch_resolved_sample": lambda proxy_url, _descriptor, byte_count, _deadline: {
                    "success": True, "status": 206, "bytes": byte_count,
                    "elapsed": 0.5 if proxy_url.endswith(":1111") else 0.05,
                    "content_prefix_sha256": "identical-media-prefix"},
            }
            globals_["MEASUREMENT"] = {"reserve_native": lambda *_args, **_kwargs: True}
            argv = ["--config", str(config_path), "--manifest", str(manifest_path),
                    "--preference-state", str(root / "state.json"),
                    "--budget", str(root / "budget.json"), "--lock-dir", str(root / "locks"),
                    "--mihomo", "/bin/true", "--force"]
            for _ in range(2):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    status = cli["main"](argv)
                self.assertEqual(status, 0, f"{output.getvalue()} calls={runtime.calls!r}")
                state = json.loads((root / "state.json").read_text())
                streaming = state["profiles"]["Streaming"]
                if streaming["preferred"] is None:
                    self.assertEqual(streaming["wins"], 1)
                    self.assertEqual(streaming["challenger"], "Fast")
            final_state = json.loads((root / "state.json").read_text())
            self.assertEqual(final_state["profiles"]["Streaming"]["preferred"], "Fast")
            self.assertEqual(runtime.order["Streaming"], ["Fast", "Slow"])
            self.assertFalse(any(method == "PUT" and path == "/proxies/Streaming"
                                 for method, path in runtime.calls))

    def test_settings_are_scoped_to_platform_groups(self):
        self.assertEqual(PREF["settings"](manifest())["profiles"]["Streaming"]["platform"], "youtube")
        bad = manifest()
        bad["media_preference"]["profiles"]["Streaming"]["platform"] = "x"
        with self.assertRaises(ValueError):
            PREF["settings"](bad)

    def test_same_sample_two_wins_switches_and_preserves_all_candidates(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            config_path, config, candidates, providers = make_fixture(root)
            runtime = Runtime(config, root)
            policy = manifest()
            samples = {"Slow": {"sample_id": "same", "success": True, "status": 206,
                                "bytes": 32768, "elapsed": 1.0, "sample_elapsed": 1.0,
                                "content_prefix_sha256": "same-hash"},
                       "Fast": {"sample_id": "same", "success": True, "status": 206,
                                "bytes": 32768, "elapsed": 0.05, "sample_elapsed": 0.05,
                                "content_prefix_sha256": "same-hash"}}

            def probe(_binary, name, _names, _definitions, _url, sample_bytes, _timeout, _dns,
                      sample_function=None, **_kwargs):
                fetched = sample_function("http://127.0.0.1:54321", None, sample_bytes, 9e9)
                result = {**fetched, **samples[name]}
                result["name"] = name
                result["fingerprint"] = "private"
                return result

            def atomic(path, data):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)

            args = call_args(root)
            for cycle in range(2):
                result = PREF["run_cycle"](
                    args, config, policy, candidates, providers, atomic_write=atomic,
                    request=runtime, probe={"probe_candidate": probe},
                    resolve_sample=lambda *_: {"url": "https://video.twimg.com/test.mp4",
                                               "sample_id": "same"},
                    fetch_sample=lambda *_: {"success": True, "status": 206,
                                             "bytes": 32768, "elapsed": 1.0,
                                             "content_prefix_sha256": "same-hash"},
                    max_requests={"x": 3, "instagram": 4, "youtube": 5},
                    reserve_native=lambda *_a, **_k: True,
                    unchanged=lambda: True, now=1000 + cycle * 60)
                self.assertEqual(result["status"], "updated")
            state = json.loads(args.preference_state.read_text())
            self.assertEqual(state["profiles"]["Streaming"]["preferred"], "Fast")
            self.assertEqual(runtime.order["Streaming"], ["Fast", "Slow"])
            self.assertEqual(set(runtime.order["Streaming"]), {"Slow", "Fast"})
            self.assertFalse(any(method == "PUT" and path.startswith("/proxies/")
                                 for method, path in runtime.calls))

    def test_prepare_is_read_only_for_live_provider_and_check_ready(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            _, config, candidates, providers = make_fixture(root)
            before = {group: (root / spec["path"][2:]).read_bytes()
                      for group, spec in providers.items()}
            runtime = Runtime(config, root)
            writes = []
            args = call_args(root, prepare=True, only_group="Streaming", only_node=["Slow", "Fast"])
            def prepare_probe(_binary, name, _names, _definitions, _url, sample_bytes,
                              _timeout, _dns, sample_function=None, **_kwargs):
                fetched = sample_function("http://127.0.0.1:54321", None, sample_bytes, 9e9)
                return {**fetched, "name": name, "success": True, "status": 206,
                        "bytes": sample_bytes, "elapsed": 1.0, "sample_elapsed": 1.0,
                        "content_prefix_sha256": "same-hash"}
            result = PREF["run_cycle"](
                args, config, manifest(), candidates, providers,
                atomic_write=lambda path, data: (writes.append(path), path.parent.mkdir(parents=True, exist_ok=True), path.write_bytes(data)),
                request=runtime, probe={"probe_candidate": prepare_probe},
                resolve_sample=lambda *_: {"url": "https://video.twimg.com/test.mp4", "sample_id": "same"},
                fetch_sample=lambda *_: {"success": True, "status": 206,
                                         "bytes": 32768, "elapsed": 1.0,
                                         "content_prefix_sha256": "same-hash"},
                max_requests={"x": 3, "instagram": 4, "youtube": 5},
                reserve_native=lambda *_a, **_k: True,
                unchanged=lambda: True, now=1000)
            self.assertEqual(result["status"], "prepared")
            self.assertEqual(set(result["groups"]), {"Streaming"})
            self.assertEqual(len(result["samples"]), 2)
            self.assertTrue(args.prepare_state.is_file())
            self.assertEqual(before, {group: (root / spec["path"][2:]).read_bytes()
                                      for group, spec in providers.items()})
            self.assertTrue((args.prepare_dir / "providers").is_dir())
            self.assertFalse(runtime.calls)

            writes.clear()
            check_args = call_args(root, check_ready=True)
            PREF["run_cycle"](
                check_args, config, manifest(), candidates, providers,
                atomic_write=lambda *a: writes.append(a), request=runtime,
                probe={"probe_candidate": lambda *a, **k: {}}, resolve_sample=lambda *_: {},
                fetch_sample=lambda *_: {}, max_requests={"x": 3, "instagram": 4, "youtube": 5},
                reserve_native=lambda *_a, **_k: True,
                unchanged=lambda: True, now=2000)
            self.assertFalse(writes)

    def test_winner_survives_unrelated_candidate_change(self):
        original = [{"name": "Winner", "server": "winner.example"},
                    {"name": "Other", "server": "other.example"}]
        old = {"profiles": {"Streaming": {
            "contract": PREF["digest"]({"version": 1, "group": "Streaming", "contract": "policy"}),
            "fingerprints": {node["name"]: PREF["digest"](node) for node in original},
            "preferred": "Winner", "challenger": None, "incumbent": None,
            "wins": 0, "cursor": 1, "next_due": 500, "last_switch_at": 100,
            "last_comparison_at": 200, "last_sample": None,
        }}}
        current = original + [{"name": "Added", "server": "added.example"}]
        kept = PREF["profile_state"](old, "Streaming", "policy", current, 1000)
        self.assertEqual(kept["preferred"], "Winner")

    def test_removed_challenger_invalidates_only_its_streak(self):
        original = [{"name": "Winner", "server": "winner.example"},
                    {"name": "Other", "server": "other.example"}]
        old = {"profiles": {"Streaming": {
            "contract": PREF["digest"]({"version": 1, "group": "Streaming", "contract": "policy"}),
            "fingerprints": {node["name"]: PREF["digest"](node) for node in original},
            "preferred": "Winner", "challenger": "Other", "incumbent": "Winner",
            "wins": 1, "cursor": 1, "next_due": 500, "last_switch_at": 100,
            "last_comparison_at": 200,
            "last_sample": {"incumbent": "Winner", "challenger": "Other",
                            "incumbent_bps": 300000, "challenger_bps": 600000},
        }}}
        kept = PREF["profile_state"](old, "Streaming", "policy", [original[0]], 1000)
        self.assertEqual(kept["preferred"], "Winner")
        self.assertIsNone(kept["challenger"])
        self.assertEqual(kept["wins"], 0)
        self.assertIsNone(kept["last_sample"])

    def test_errors_are_inconclusive_and_double_slow_does_not_promote(self):
        policy = PREF["settings"](manifest())
        state = {"wins": 1, "challenger": "Fast", "incumbent": "Slow"}
        denied = {"sample_id": "id", "status": 403, "error": "MediaHTTP403"}
        good = {"sample_id": "id", "success": True, "status": 206, "bytes": 32768,
                "elapsed": 2.0, "content_prefix_sha256": "hash"}
        self.assertEqual(PREF["compare"](state, "Slow", "Fast", denied, good, "id", policy, 10)["wins"], 1)
        slow = {**good, "elapsed": 100}
        state = PREF["compare"](state, "Slow", "Fast", slow, good, "id", policy, 10)
        state = PREF["compare"](state, "Slow", "Fast", slow, good, "id", policy, 20)
        self.assertIsNone(state.get("preferred"))


if __name__ == "__main__":
    unittest.main()
