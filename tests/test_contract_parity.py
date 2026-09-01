import hashlib
import json
import os
import unittest
from pathlib import Path


class ContractParityTests(unittest.TestCase):
    CONTRACTS_DIR = Path(__file__).parents[1] / "contracts/media-agent"
    LOCK_PATH = CONTRACTS_DIR / "shared-contracts-lock-v1.json"
    UPSTREAM_REPOSITORY = "dgy-github/microcodex-short-drama-studio"
    UPSTREAM_ENV = "MICROCODEX_MAIN_CONTRACTS"

    @staticmethod
    def _read_json(path: Path):
        def reject_non_standard_constant(value: str):
            raise ValueError(f"{path} contains non-standard JSON constant {value!r}")

        return json.loads(
            path.read_text(encoding="utf-8"),
            parse_constant=reject_non_standard_constant,
        )

    @classmethod
    def _canonical_digest(cls, path: Path) -> str:
        canonical = json.dumps(
            cls._read_json(path),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        return hashlib.sha256(canonical).hexdigest()

    def _locked_contracts(self):
        lock = self._read_json(self.LOCK_PATH)
        self.assertEqual(
            set(lock), {"$schema", "$id", "schema", "source", "contracts"},
            "unexpected shared-contract lock fields",
        )
        self.assertEqual(lock["schema"], "media-agent-contract-lock/v1")
        self.assertEqual(
            set(lock["source"]), {"repository", "revision", "contracts_path"},
            "unexpected shared-contract source fields",
        )
        self.assertEqual(lock["source"]["repository"], self.UPSTREAM_REPOSITORY)
        self.assertRegex(lock["source"]["revision"], r"^[0-9a-f]{40}$")
        self.assertEqual(lock["source"]["contracts_path"], "contracts/media-agent")
        self.assertIsInstance(lock["contracts"], list)
        self.assertGreater(len(lock["contracts"]), 0)

        locked = {}
        for entry in lock["contracts"]:
            self.assertEqual(set(entry), {"name", "canonical_sha256"})
            name = entry["name"]
            self.assertRegex(name, r"^[A-Za-z0-9][A-Za-z0-9._-]*\.json$")
            self.assertEqual(Path(name).name, name)
            self.assertRegex(entry["canonical_sha256"], r"^[0-9a-f]{64}$")
            self.assertNotIn(name, locked, f"duplicate contract lock entry: {name}")
            locked[name] = entry["canonical_sha256"]
        self.assertEqual(list(locked), sorted(locked), "contract lock entries must be sorted")
        return locked

    def test_vendored_task_contracts_match_the_lock(self):
        """Always detect local contract drift, even without a sibling checkout."""
        for name, expected_digest in self._locked_contracts().items():
            path = self.CONTRACTS_DIR / name
            self.assertTrue(path.is_file(), f"missing vendored contract: {name}")
            self.assertEqual(self._canonical_digest(path), expected_digest, name)

    def test_locked_task_contracts_match_the_checked_out_rust_project(self):
        """CI supplies an upstream checkout; local runs may opt in with an env var."""
        configured = os.environ.get(self.UPSTREAM_ENV)
        if not configured:
            in_ci = os.environ.get("CI", "").lower() == "true" or os.environ.get("GITHUB_ACTIONS") == "true"
            if in_ci:
                self.fail(
                    f"{self.UPSTREAM_ENV} must be set in CI; refusing to hide parity drift"
                )
            self.skipTest(f"{self.UPSTREAM_ENV} is required for cross-repository parity")
        upstream = Path(configured)
        self.assertTrue(upstream.is_dir(), f"upstream contracts directory does not exist: {upstream}")
        for name, expected_digest in self._locked_contracts().items():
            local_path = self.CONTRACTS_DIR / name
            upstream_path = upstream / name
            self.assertTrue(upstream_path.is_file(), f"upstream contract is missing: {name}")
            self.assertEqual(self._canonical_digest(upstream_path), expected_digest, name)
            self.assertEqual(
                self._canonical_digest(local_path),
                self._canonical_digest(upstream_path),
                name,
            )


class RustWireContractTests(unittest.TestCase):
    """Keep the execution projection pinned to the Rust parser revision."""

    CONTRACTS_DIR = Path(__file__).parents[1] / "contracts/media-agent"
    LOCK_PATH = CONTRACTS_DIR / "rust-wire-contract-lock-v1.json"
    UPSTREAM_ENV = "MICROCODEX_MAIN_CONTRACTS"

    @staticmethod
    def _read_json(path: Path):
        return json.loads(path.read_text(encoding="utf-8"), parse_constant=lambda value: (_ for _ in ()).throw(
            ValueError(f"non-standard JSON constant: {value}")
        ))

    @classmethod
    def _canonical_digest(cls, path: Path) -> str:
        value = cls._read_json(path)
        encoded = json.dumps(value, ensure_ascii=False, sort_keys=True,
                             separators=(",", ":"), allow_nan=False).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def test_locked_rust_wire_contract_matches_upstream_when_configured(self):
        lock = self._read_json(self.LOCK_PATH)
        shared_lock = self._read_json(self.CONTRACTS_DIR / "shared-contracts-lock-v1.json")
        self.assertEqual(set(lock), {"$schema", "$id", "schema", "source", "contracts"})
        self.assertEqual(lock["schema"], "media-agent-rust-wire-contract-lock/v1")
        self.assertEqual(lock["source"]["repository"], "dgy-github/microcodex-short-drama-studio")
        self.assertRegex(lock["source"]["revision"], r"^[0-9a-f]{40}$")
        self.assertEqual(lock["source"]["contracts_path"], "contracts/media-agent")
        self.assertEqual(lock["source"], shared_lock["source"])
        self.assertEqual(len(lock["contracts"]), 1)
        entry = lock["contracts"][0]
        self.assertEqual(set(entry), {"name", "canonical_sha256"})
        self.assertEqual(entry["name"], "video-generation-request-v1.json")
        self.assertRegex(entry["canonical_sha256"], r"^[0-9a-f]{64}$")
        local_path = self.CONTRACTS_DIR / entry["name"]
        self.assertTrue(local_path.is_file(), f"missing vendored Rust wire contract: {local_path}")
        self.assertEqual(self._canonical_digest(local_path), entry["canonical_sha256"])

        configured = os.environ.get(self.UPSTREAM_ENV)
        if not configured:
            in_ci = os.environ.get("CI", "").lower() == "true" or os.environ.get("GITHUB_ACTIONS") == "true"
            if in_ci:
                self.fail(f"{self.UPSTREAM_ENV} must be set in CI; refusing to hide Rust wire drift")
            self.skipTest(f"{self.UPSTREAM_ENV} is required for Rust wire parity")
        upstream_path = Path(configured) / entry["name"]
        self.assertTrue(upstream_path.is_file(), f"missing upstream Rust wire contract: {upstream_path}")
        self.assertEqual(self._canonical_digest(upstream_path), entry["canonical_sha256"])
        self.assertEqual(self._canonical_digest(local_path), self._canonical_digest(upstream_path))

if __name__ == "__main__":
    unittest.main()
