from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
import re
import subprocess
import tempfile
from typing import Any

from .sdk_campaign_index import (
    is_javascript_validation, verified_index_content, verify_immutable_product_indexes,
    verify_sdk_validation_index_object, verify_build_key_output_consistency,
)
from .contract_projection import VerifiedContractProjection, VerifiedContractExecutionProjection, verify_contract_component_projection
from .inventory import (
    canonical_json_bytes,
    git_file_inventory,
    load_canonical_json_bytes,
    read_regular_file_bytes,
    require_array,
    require_exact_keys,
    require_integer,
    require_relative_path,
    require_semver,
    require_sha256,
    require_string,
    sha256_bytes,
    tree_entries,
)
from .index import (
    _verify_index_receipt,
    IndexEntrySource,
    release_attested_contract_admission,
    release_attested_runtime_variant_admission,
    release_attested_runtime_aggregate_admission,
    verify_contract_index_object,
    verify_native_runtime_index_object,
    verify_adapter_runtime_index_object,
    SignedProductIndex,
    stable_index_identity,
    verify_release_product_index,
    verify_signed_product_index,
)
from .plan import (
    verify_contract_execution_projection,
    VerifiedRuntimeValidationProjection,
    _validated_versions,
    attach_runtime_binary_identity,
    plan_phase,
    runtime_validation_dependencies,
    verified_phase_flags_digest,
    verified_phase_toolchain_digest,
    verify_runtime_validation_projection,
    native_runtime_validation_dependencies, _native_runtime_projections_from_request,
    sdk_validation_dependencies,
    javascript_validation_dependencies,
    NATIVE_RUNTIME_EVIDENCE_KEYS, VerifiedNativeRuntimeProjection,
    _native_runtime_projection_from_record, _contract_projection_from_request_components,
)
from .receipt import output_inventory_digest, validate_phase_receipt
from .runtime_adapter_content import (
    VerifiedAdapterRuntimeProjection, adapter_comparison_provider, decode_adapter_comparison_records,
)
from .receipt import build_key_payload
from .sdk_validation import VerifiedSdkValidationProjection, decode_sdk_validation_records
from .sdk_apple_validation_admission import AppleValidationAdmission
from .sdk_apple_package_admission import ApplePackageAdmission
from .sdk_facade_metadata_admission import FacadeMetadataAdmission
from .sdk_android_metadata_admission import AndroidMetadataAdmission
from .registry import (
    NATIVE_TARGETS,
    PHASE_INSTANCE_IDS,
    PhaseInstanceId,
    phase_instance_dependencies,
    required_contract_components,
    required_toolchain_profile,
)
from .restore import (
    CacheObjectError,
    bounded_verify,
    verification_scoped,
    object_relative_path,
    restore_local_object,
    restore_object,
    store_local_object,
    verify_object,
)
from .selection import _inventory_owners, _normalized_paths, metadata_recipe_inventory


SOURCES = ("stable", "promoted-main", "same-pr", "local")
MATRIX_PRODUCTS = ("contract", "runtime", "sdk")
_ENVELOPE_KEYS = {"receipt", "receiptBytes", "receiptSha256", "objectSha256"}
_PHASE_INPUT_KEYS = {
    "inventory",
    "versions",
    "toolchain_profile_digest",
    "flags_digest",
}
_GIT_OBJECT_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_IDENTITY_KEYS = {"product", "component", "phase", "target"}
_AUTHORITY_KEYS = _IDENTITY_KEYS | {
    "toolchainProfileDigest",
    "flagsDigest",
    "outputSchemaVersion",
}
_AVAILABLE_OBJECT_KEYS = _IDENTITY_KEYS | {
    "buildKey",
    "receiptSha256",
    "objectSha256",
    "objectPath",
}
_REMOTE_CATALOG_KEYS = {
    "manifest",
    "signature",
    "publicKey",
    "keyring",
    "keysDirectory",
    "contractAttestation",
    "contractAttestationSignature",
    "contractPublicKey",
    "objects",
}
_CONTRACT_EVIDENCE_KEYS = {
    "attestation",
    "attestationSignature",
    "publicKey",
    "expectedTrustDomain",
    "keyring",
    "keysDirectory",
}
_RUNTIME_VALIDATION_EVIDENCE_KEYS = _IDENTITY_KEYS | {"reports"}


class ReuseLookupError(ValueError):
    """A matching remote or local reuse candidate failed verification."""


@dataclass(frozen=True, slots=True)
class RemoteCatalog:
    manifest: Path
    signature: Path
    objects: Mapping[str, Path | None]
    public_key: Path | None = None
    keyring: Path | None = None
    keys_directory: Path | None = None
    contract_attestation: Path | None = None
    contract_attestation_signature: Path | None = None
    contract_public_key: Path | None = None


def catalog_sequence(value):
    """Accept legacy single catalogs and ordered historical fallbacks."""
    return () if value is None else tuple(value) if isinstance(value, (list, tuple)) else (value,)


@dataclass(frozen=True, slots=True)
class LocalCandidate:
    receipt_sha256: str
    destination: Path


@dataclass(frozen=True, slots=True)
class LocalCatalog:
    cache_root: Path
    candidates: Mapping[str, tuple[LocalCandidate, ...]]


@dataclass(frozen=True, slots=True)
class _RemoteCandidate:
    entry: dict[str, Any]
    object_path: Path | None
    index_sha256: str
    catalog: RemoteCatalog


@contextmanager
def _captured_release_candidate(candidate: _RemoteCandidate):
    """One caller policy authenticates both the original index and its evidence."""
    from .sdk_inputs import _copy_file
    from .signatures import load_keyring, public_key_path

    catalog = candidate.catalog
    if catalog.keyring is None or catalog.keys_directory is None:
        raise ValueError("Release reuse requires caller-pinned catalog keys")
    with tempfile.TemporaryDirectory(prefix="release-catalog-policy-") as temporary:
        root = Path(temporary).resolve()
        keyring, keys = root / "keyring.json", root / "keys"
        _copy_file(catalog.keyring, keyring)
        keys.mkdir()
        policy = load_keyring(keyring, catalog.keys_directory)
        for record in ([policy["activeKey"]] if policy["activeKey"] else []) + policy["retiredKeys"]:
            name = record["keyId"]
            _copy_file(public_key_path(catalog.keys_directory, name), keys / f"{name}.pub")
        manifest, signature = root / "product-index.json", root / "product-index.sig"
        _copy_file(catalog.manifest, manifest)
        _copy_file(catalog.signature, signature)
        index, index_bytes = verify_release_product_index(
            SignedProductIndex(manifest, signature), keyring_path=keyring, keys_directory=keys)
        if sha256_bytes(index_bytes) != candidate.index_sha256:
            raise ValueError("Release product index changed during reuse")
        yield replace(candidate, catalog=replace(catalog, manifest=manifest, signature=signature,
                                                keyring=keyring, keys_directory=keys)), index


@dataclass(frozen=True, slots=True)
class _LookupResult:
    envelope: dict[str, Any] | None
    reason: str | None
    transport_source: dict[str, Any] | None = None
    object_path: Path | None = None


def _identity(receipt: dict[str, Any]) -> PhaseInstanceId:
    return PhaseInstanceId(
        receipt["product"],
        receipt["component"],
        receipt["phase"],
        receipt["target"],
    )


def _runtime_compatibility_version(product_version: str) -> str:
    major, minor, _ = product_version.split("-", 1)[0].split(".")
    return f"{major}.{minor}.0"


def _validate_envelope(
    value: Any,
    *,
    expected_plan: dict[str, Any] | None = None,
) -> tuple[PhaseInstanceId, dict[str, Any]]:
    envelope = require_exact_keys(value, _ENVELOPE_KEYS, "receipt envelope")
    receipt_bytes = envelope["receiptBytes"]
    if type(receipt_bytes) is not bytes:
        raise ValueError("receipt envelope.receiptBytes must be bytes")
    receipt = validate_phase_receipt(envelope["receipt"])
    if load_canonical_json_bytes(receipt_bytes) != receipt:
        raise ValueError("receipt envelope bytes do not match its receipt")
    if require_sha256(envelope["receiptSha256"], "receipt envelope.receiptSha256") != sha256_bytes(
        receipt_bytes
    ):
        raise ValueError("receipt envelope SHA-256 does not match its receipt bytes")
    require_sha256(envelope["objectSha256"], "receipt envelope.objectSha256")

    instance = _identity(receipt)
    if instance not in PHASE_INSTANCE_IDS:
        raise ValueError(f"Receipt envelope has an unknown phase instance: {instance}")
    if receipt["product"] == "runtime" and receipt["component"] != "runtime-aggregate":
        compatibility = _runtime_compatibility_version(receipt["productVersion"])
        if receipt["inputs"]["versionIdentity"] != compatibility:
            raise ValueError("Runtime receipt productVersion has an incompatible compatibility identity")
    if expected_plan is not None:
        planned = PhaseInstanceId(
            expected_plan["product"],
            expected_plan["component"],
            expected_plan["phase"],
            expected_plan["target"],
        )
        if instance != planned:
            raise ValueError("Receipt envelope identity does not match the planned phase")
        if (
            receipt["buildKey"] != expected_plan["buildKey"]
            or build_key_payload(
                product=receipt["product"],
                component=receipt["component"],
                phase=receipt["phase"],
                target=receipt["target"],
                inputs=receipt["inputs"],
            ) != build_key_payload(
                product=expected_plan["product"],
                component=expected_plan["component"],
                phase=expected_plan["phase"],
                target=expected_plan["target"],
                inputs=expected_plan["inputs"],
            )
        ):
            raise ValueError("Receipt envelope build-key inputs do not match the planned phase")
    return instance, envelope


class LookupSession:
    """A run-scoped, preverified catalog and cache lookup session."""

    def __init__(
        self,
        *,
        repository: str,
        pull_request: int | None,
        restore_root: Path | None = None,
        stable: Iterable[RemoteCatalog] = (),
        promoted_main: RemoteCatalog | Iterable[RemoteCatalog] | None = None,
        same_pr: RemoteCatalog | Iterable[RemoteCatalog] | None = None,
        local: LocalCatalog | None = None,
        native_runtime_projection=None,
        native_runtime_evidence=None,
        adapter_runtime_projection=None,
        adapter_runtime_evidence=None,
        runtime_aggregate_evidence=None,
        sdk_validation_projection=None,
        sdk_javascript_index_projection=None,
    ) -> None:
        self.repository = require_relative_path(repository, "lookup repository")
        if self.repository.count("/") != 1:
            raise ValueError("lookup repository must be an owner/repository pair")
        self.pull_request = (
            None if pull_request is None else require_integer(pull_request, "lookup pull request", 1)
        )
        self._restore_root = None if restore_root is None else Path(restore_root)
        self._contract_stages: dict[tuple[str, str], Path] = {}
        self._execution_projections: dict[tuple[str, str, str], VerifiedContractExecutionProjection] = {}
        if native_runtime_projection is not None and not callable(native_runtime_projection):
            raise ValueError("Native Runtime comparison provider must be callable")
        self._native_runtime_projection = native_runtime_projection
        self._native_runtime_evidence = {} if native_runtime_evidence is None else dict(native_runtime_evidence)
        self._native_projections: dict[bytes, VerifiedNativeRuntimeProjection] = {}
        if adapter_runtime_projection is not None and not callable(adapter_runtime_projection):
            raise ValueError("Adapter Runtime comparison provider must be callable")
        self._adapter_runtime_projection = adapter_runtime_projection
        self._adapter_runtime_evidence = {} if adapter_runtime_evidence is None else dict(adapter_runtime_evidence)
        self._runtime_aggregate_evidence = {} if runtime_aggregate_evidence is None else {
            require_sha256(digest, "Aggregate original receipt"): Path(path)
            for digest, path in runtime_aggregate_evidence.items()}
        self._adapter_projections: dict[bytes, VerifiedAdapterRuntimeProjection] = {}
        if sdk_validation_projection is not None and not callable(sdk_validation_projection):
            raise ValueError("SDK validation comparison provider must be callable")
        self._sdk_validation_projection = sdk_validation_projection
        if sdk_javascript_index_projection is not None and not callable(sdk_javascript_index_projection):
            raise ValueError("JavaScript index comparison provider must be caller-owned and callable")
        self._sdk_javascript_index_projection = sdk_javascript_index_projection
        self._sdk_projections: dict[bytes, Any] = {}
        self._remote: dict[str, dict[str, list[_RemoteCandidate]]] = {
            source: {} for source in SOURCES[:-1]
        }
        loaded_indexes: list[dict[str, Any]] = []
        stable_indexes = []
        for catalog in stable:
            index = self._load_catalog("stable", catalog)
            for prior in stable_indexes:
                verify_immutable_product_indexes(
                    prior, index, contract_execution_projection=self._catalog_execution_projection,
                    native_runtime_projection=self._catalog_native_projection,
                    adapter_runtime_projection=self._catalog_adapter_projection,
                    sdk_validation_projection=self._catalog_sdk_projection,
                )
            stable_indexes.append(index)
            loaded_indexes.append(index)
        for source, values in (("promoted-main", promoted_main), ("same-pr", same_pr)):
            for catalog in catalog_sequence(values):
                loaded_indexes.append(self._load_catalog(source, catalog))
        self._reject_conflicting_catalog_outputs(loaded_indexes)
        self._local = self._snapshot_local(local)

    def _load_catalog(self, source: str, catalog: RemoteCatalog) -> dict[str, Any]:
        if not isinstance(catalog, RemoteCatalog):
            raise ValueError(f"{source} catalog must be a RemoteCatalog")
        manifest = Path(catalog.manifest)
        signed = SignedProductIndex(manifest, Path(catalog.signature))
        if source in {"stable", "promoted-main"}:
            if catalog.public_key is not None or catalog.keyring is None or catalog.keys_directory is None:
                raise ValueError(
                    f"{source} catalog requires release trust through tracked release key inputs",
                )
            index, contents = verify_release_product_index(
                signed,
                keyring_path=Path(catalog.keyring),
                keys_directory=Path(catalog.keys_directory),
            )
        else:
            if catalog.public_key is None or catalog.keyring is not None or catalog.keys_directory is not None:
                raise ValueError("same-pr catalog requires only an explicit development public key")
            index, contents = verify_signed_product_index(signed, Path(catalog.public_key))
        if index["repository"] != self.repository:
            raise ValueError(f"{source} product index repository mismatch")
        context = index["context"]
        expected_kind = {
            "stable": "stable",
            "promoted-main": "promoted-main",
            "same-pr": "pull-request",
        }[source]
        if context["kind"] != expected_kind:
            raise ValueError(f"{source} product index context mismatch")
        if source in {"stable", "promoted-main"} and index["trustDomain"] != "release":
            raise ValueError(f"{source} product index must have release trust")
        if source == "same-pr" and (
            index["trustDomain"] != "development"
            or self.pull_request is None
            or context["pullRequest"] != self.pull_request
        ):
            raise ValueError("same-pr product index must have development trust for the current PR")
        if source == "stable":
            stable_index_identity(index)

        if not isinstance(catalog.objects, Mapping):
            raise ValueError(f"{source} catalog objects must be a mapping")
        entries = {entry["buildKey"]: entry for entry in index["entries"]}
        if not set(catalog.objects).issubset(entries):
            raise ValueError(f"{source} catalog contains an object without an index entry")
        for build_key, entry in entries.items():
            supplied = catalog.objects.get(build_key)
            object_path = None if supplied is None else Path(supplied)
            self._remote[source].setdefault(build_key, []).append(
                _RemoteCandidate(entry, object_path, sha256_bytes(contents), catalog)
            )
        return index

    def _catalog_execution_projection(self, entry: dict[str, Any]) -> VerifiedContractExecutionProjection:
        key = (entry["buildKey"], entry["receiptSha256"], entry["outputInventoryDigest"])
        if key in self._execution_projections:
            return self._execution_projections[key]
        for catalog in self._remote.values():
            for candidate in catalog.get(entry["buildKey"], ()):
                if candidate.entry != entry or candidate.object_path is None:
                    continue
                try:
                    proof = verify_contract_index_object(entry, candidate.object_path)
                except FileNotFoundError:
                    continue
                self._execution_projections[key] = proof
                return proof
        raise ValueError("Conflicting Contract execution inventories require both authenticated objects")

    def _catalog_native_projection(self, entry: dict[str, Any]) -> VerifiedNativeRuntimeProjection:
        key = canonical_json_bytes(entry)
        if key in self._native_projections:
            return self._native_projections[key]
        for catalog in self._remote.values():
            for candidate in catalog.get(entry["buildKey"], ()):
                if candidate.entry != entry or candidate.object_path is None:
                    continue
                try:
                    proof = verify_native_runtime_index_object(entry, candidate.object_path, self._native_runtime_projection)
                except FileNotFoundError:
                    continue
                self._native_projections[key] = proof
                return proof
        raise ValueError("Conflicting native Runtime inventories require both authenticated objects")

    def _reject_conflicting_catalog_outputs(self, indexes: list[dict[str, Any]]) -> None:
        entries_by_key: dict[str, dict[str, Any]] = {}
        for index in indexes:
            for entry in index["entries"]:
                prior = entries_by_key.setdefault(entry["buildKey"], entry)
                if prior["outputs"] != entry["outputs"]:
                    left = verified_index_content(prior, self._catalog_execution_projection,
                                                  self._catalog_native_projection, self._catalog_adapter_projection,
                                                  self._catalog_sdk_projection)
                    right = verified_index_content(entry, self._catalog_execution_projection,
                                                   self._catalog_native_projection, self._catalog_adapter_projection,
                                                   self._catalog_sdk_projection)
                    if left["outputs"] != right["outputs"]:
                        raise ValueError("Signed product indexes conflict for an identical build key")

    def _catalog_adapter_projection(self, entry: dict[str, Any]) -> VerifiedAdapterRuntimeProjection:
        key = canonical_json_bytes(entry)
        if key in self._adapter_projections:
            return self._adapter_projections[key]
        for catalog in self._remote.values():
            for candidate in catalog.get(entry["buildKey"], ()):
                if candidate.entry != entry or candidate.object_path is None:
                    continue
                try:
                    proof = verify_adapter_runtime_index_object(entry, candidate.object_path, self._adapter_runtime_projection)
                except FileNotFoundError:
                    continue
                self._adapter_projections[key] = proof
                return proof
        raise ValueError("Conflicting adapter Runtime inventories require both authenticated objects")

    def _catalog_sdk_projection(self, entry: dict[str, Any]):
        key = canonical_json_bytes(entry)
        if key in self._sdk_projections:
            return self._sdk_projections[key]
        for catalog in self._remote.values():
            for candidate in catalog.get(entry["buildKey"], ()):
                if candidate.entry != entry or candidate.object_path is None:
                    continue
                try:
                    provider = (self._sdk_javascript_index_projection if is_javascript_validation(entry)
                                else self._sdk_validation_projection)
                    proof = verify_sdk_validation_index_object(entry, candidate.object_path, provider)
                except FileNotFoundError:
                    continue
                self._sdk_projections[key] = proof
                return proof
        raise ValueError("Conflicting SDK validation inventories require both authenticated objects")

    @staticmethod
    def _snapshot_local(local: LocalCatalog | None) -> LocalCatalog | None:
        if local is None:
            return None
        if not isinstance(local, LocalCatalog) or not isinstance(local.candidates, Mapping):
            raise ValueError("local catalog is invalid")
        candidates: dict[str, tuple[LocalCandidate, ...]] = {}
        for build_key, values in local.candidates.items():
            require_sha256(build_key, "local catalog build key")
            if type(values) is not tuple or any(not isinstance(value, LocalCandidate) for value in values):
                raise ValueError("local catalog candidates must be tuples of LocalCandidate")
            for value in values:
                require_sha256(value.receipt_sha256, "local candidate receipt SHA-256")
            candidates[build_key] = values
        return LocalCatalog(Path(local.cache_root), candidates)

    @contextmanager
    def sdk_default_runtime(self, *, repository_root: Path, repository_revision: str, sdk_version: str):
        """Elect a released default dependency, never a current-source Runtime plan.

        Consume/copy the captured handoff inside this context. Current Contract
        compatibility and SDK packaging checks remain mandatory downstream.
        This does not replace fresh same-PR/local Runtime handoffs. Publish any
        copied inputs only after context exit verifies the captured originals.
        """
        from .runtime_aggregate_handoff import verified_runtime_aggregate_handoff
        from .sdk_release_selection import read_sdk_release_selection, read_sdk_runtime_compatibility_policy

        selected = read_sdk_release_selection(repository_root, repository_revision)
        read_sdk_runtime_compatibility_policy(repository_root, repository_revision)
        if sdk_version != selected["sdkVersion"]:
            raise ValueError("SDK dependency election differs from original SDK version")
        identity = PhaseInstanceId("runtime", "runtime-aggregate", "metadata", "aggregate")
        for source in ("stable", "promoted-main"):
            for candidates in self._remote[source].values():
                for candidate in candidates:
                    entry = candidate.entry
                    if _identity(entry) != identity or entry["productVersion"] != selected["defaultRuntimeVersion"]:
                        continue
                    carrier = self._runtime_aggregate_evidence.get(entry["receiptSha256"])
                    if candidate.object_path is None or carrier is None:
                        continue
                    try:
                        verified = verify_object(candidate.object_path, build_key=entry["buildKey"],
                                                 receipt_sha256=entry["receiptSha256"])
                    except FileNotFoundError:
                        continue
                    envelope = {"receipt": verified["receipt"], "receiptBytes": verified["receiptBytes"],
                                "receiptSha256": entry["receiptSha256"], "objectSha256": verified["objectSha256"]}
                    _validate_envelope(envelope)
                    _verify_index_receipt(entry, envelope)
                    if envelope["receipt"]["inputs"]["versionIdentity"] != selected["defaultRuntimeVersion"]:
                        raise ValueError("SDK default aggregate has an incompatible version identity")
                    with _captured_release_candidate(candidate) as (captured, _):
                        with verified_runtime_aggregate_handoff(carrier, keyring=captured.catalog.keyring,
                                keys_directory=captured.catalog.keys_directory) as handoff:
                            if handoff["receiptBytes"][identity] != envelope["receiptBytes"]:
                                raise ValueError("SDK default carrier differs from indexed original aggregate")
                            yield {"envelope": envelope, "handoff": handoff, "transportSource": {
                                "kind": source, "indexSha256": candidate.index_sha256,
                                "artifactName": entry["artifactName"], "artifactSha256": entry["artifactSha256"],
                            }}
                    return
        raise ValueError("Authenticated SDK default Runtime is unavailable")

    def _remote_lookup(self, source: str, plan: dict[str, Any]) -> _LookupResult:
        catalogs = self._remote[source]
        if not catalogs:
            return _LookupResult(None, "no-index")
        candidates = catalogs.get(plan["buildKey"])
        if not candidates:
            return _LookupResult(None, "no-entry")
        for candidate in candidates:
            path = candidate.object_path
            if path is None:
                continue
            try:
                path.lstat()
            except FileNotFoundError:
                continue
            except OSError as error:
                raise ReuseLookupError(f"{source} matching object availability check failed") from error
            try:
                verified = verify_object(
                    path,
                    build_key=plan["buildKey"],
                    receipt_sha256=candidate.entry["receiptSha256"],
                )
                envelope = {
                    "receipt": verified["receipt"],
                    "receiptBytes": verified["receiptBytes"],
                    "receiptSha256": candidate.entry["receiptSha256"],
                    "objectSha256": verified["objectSha256"],
                }
                _validate_envelope(envelope, expected_plan=plan)
                _verify_index_receipt(candidate.entry, envelope)
                identity = _identity(envelope["receipt"])
                expected_trust = "development" if source == "same-pr" else "release"
                if envelope["receipt"]["trustDomain"] != expected_trust:
                    if not (
                        source in {"stable", "promoted-main"}
                        and envelope["receipt"]["trustDomain"] == "development"
                    ):
                        raise ValueError("Restored receipt trust does not match its product index source")
                    with _captured_release_candidate(candidate) as (captured, index):
                        if (identity.product, identity.component, identity.target) == ("contract", "contract", "common"):
                            self._verify_release_attested_contract(path, envelope, captured, index)
                        elif identity.product == "runtime" and identity.component == identity.target in NATIVE_TARGETS:
                            self._verify_release_attested_native_runtime(envelope, captured, index)
                        elif identity == PhaseInstanceId("runtime", "runtime-aggregate", "metadata", "aggregate"):
                            self._verify_release_attested_runtime_aggregate(envelope, captured)
                        elif source == "promoted-main" and identity.product == "sdk":
                            from .sdk_campaign_index import verify_release_sdk_campaign_objects
                            # Completed original comparisons share private custody;
                            # the captured signature and caller policy still check.
                            originals = verify_release_sdk_campaign_objects(
                                index, captured.catalog.objects, repository=self.repository)
                            original = originals.get(identity)
                            if (original is None or original["receiptBytes"] != envelope["receiptBytes"]
                                    or original["objectSha256"] != envelope["objectSha256"]):
                                raise ValueError("SDK promoted original differs from selected receipt or object")
                        else:
                            raise ValueError("Restored receipt trust does not match its product index source")
                elif source == "promoted-main" and identity.product == "sdk":
                    raise ValueError("Promoted SDK requires the original development receipt and all-62 admission")
                if identity.product == "contract" and identity.phase in {"binary", "metadata"} and self._restore_root is not None:
                    self._restore_contract_stage(path, envelope)
            except (CacheObjectError, OSError, TypeError, ValueError) as error:
                raise ReuseLookupError(f"{source} matching object or index entry is corrupt") from error
            return _LookupResult(envelope, None, {
                "kind": source,
                "indexSha256": candidate.index_sha256,
                "artifactName": candidate.entry["artifactName"],
                "artifactSha256": candidate.entry["artifactSha256"],
            }, path)
        return _LookupResult(None, "artifact-unavailable")

    def _verify_release_attested_native_runtime(self, envelope, candidate, index):
        from .c_abi import TARGET_SPECS

        catalog = candidate.catalog
        if catalog.keyring is None or catalog.keys_directory is None:
            raise ValueError("Release native Runtime reuse requires caller-pinned catalog keys")
        receipt = envelope["receipt"]
        metadata_entries = [entry for entry in index["entries"] if
                            _identity(entry) == PhaseInstanceId("runtime", receipt["target"], "metadata", receipt["target"])]
        if len(metadata_entries) != 1:
            raise ValueError("Release native Runtime reuse requires its indexed metadata receipt")
        matches = []
        for validation_digest, (_, runtime) in self._native_runtime_evidence.items():
            if runtime["target"] != receipt["target"]:
                continue
            originals = {phase: read_regular_file_bytes(Path(path), max_bytes=16 * 1024 * 1024,
                                                       reject_symlink_parents=True)
                         for phase, path in runtime["phaseReceipts"].items()}
            metadata_digest = sha256_bytes(originals["metadata"])
            if metadata_digest != metadata_entries[0]["receiptSha256"]:
                continue
            _verify_index_receipt(metadata_entries[0], {
                "receipt": validate_phase_receipt(load_canonical_json_bytes(originals["metadata"])),
                "receiptSha256": metadata_digest,
            })
            if originals[receipt["phase"]] != envelope["receiptBytes"]:
                continue
            if sha256_bytes(originals["validation"]) != validation_digest:
                raise ValueError("Native Runtime release evidence differs from its original validation receipt")
            matches.append((runtime, originals))
        if len(matches) != 1:
            raise ValueError("Native Runtime release reuse lacks its exact original phase evidence")
        runtime, originals = matches[0]
        target = receipt["target"]
        spec = next(spec for spec in TARGET_SPECS.values() if spec.classifier == f"c-abi-{target}")
        with tempfile.TemporaryDirectory(prefix="release-native-runtime-receipts-") as temporary:
            phases = {phase: Path(temporary).resolve() / f"{phase}.json" for phase in originals}
            for phase, path in phases.items():
                path.write_bytes(originals[phase])
            release_attested_runtime_variant_admission(
                IndexEntrySource(envelope["receiptBytes"], candidate.entry["artifactName"]),
                payload=Path(runtime["payload"]),
                **{f"{phase}_receipt": path for phase, path in phases.items()},
                validation_evidence=Path(runtime["stageRoot"]) / target / "validation/outputs/native" / f"desktop-runtime-{spec.target}.json",
                attestation=Path(runtime["attestation"]), signature=Path(runtime["attestationSignature"]),
                public_key=Path(runtime["publicKey"]), keyring=catalog.keyring, keys_directory=catalog.keys_directory,
            )

    def _verify_release_attested_runtime_aggregate(self, envelope, candidate):
        from .sdk_inputs import _copy_file

        catalog = candidate.catalog
        if catalog.keyring is None or catalog.keys_directory is None:
            raise ValueError("Release Runtime aggregate reuse requires caller-pinned catalog keys")
        retained = self._runtime_aggregate_evidence.get(envelope["receiptSha256"])
        if retained is not None:
            from .runtime_aggregate_handoff import verified_runtime_aggregate_handoff
            with verified_runtime_aggregate_handoff(retained, keyring=catalog.keyring,
                                                   keys_directory=catalog.keys_directory) as verified:
                identity = PhaseInstanceId("runtime", "runtime-aggregate", "metadata", "aggregate")
                if verified["receiptBytes"][identity] != envelope["receiptBytes"]:
                    raise ValueError("Complete aggregate carrier differs from the indexed original receipt")
            return
        matched = None
        for arguments in self._adapter_runtime_evidence.values():
            inputs = arguments["aggregate_inputs"]
            original = read_regular_file_bytes(
                Path(inputs["aggregate_metadata_receipt"]), max_bytes=16 * 1024 * 1024,
                reject_symlink_parents=True)
            if original == envelope["receiptBytes"]:
                matched = arguments
                break
        if matched is None:
            raise ValueError("Runtime aggregate release reuse lacks its exact original metadata evidence")
        inputs = matched["aggregate_inputs"]
        with tempfile.TemporaryDirectory(prefix="release-runtime-aggregate-inputs-") as temporary:
            root = Path(temporary).resolve()
            captured = {}

            def capture(value):
                path = Path(value)
                if path not in captured:
                    destination = root / "originals" / str(len(captured)) / path.name
                    _copy_file(path, destination, max_bytes=1024 * 1024 * 1024)
                    captured[path] = destination
                return captured[path]

            metadata = root / "selected-metadata.json"
            metadata.write_bytes(envelope["receiptBytes"])
            keyring, keys = catalog.keyring, catalog.keys_directory
            release_attested_runtime_aggregate_admission(
                IndexEntrySource(envelope["receiptBytes"], candidate.entry["artifactName"]),
                manifest=capture(matched["aggregate_manifest"]), metadata_receipt=metadata,
                attestation=capture(inputs["aggregate_attestation"]),
                signature=capture(inputs["aggregate_attestation_signature"]),
                public_key=capture(inputs["aggregate_public_key"]),
                **{field: {target: capture(path) for target, path in inputs[field].items()} for field in (
                    "variant_bundles", "variant_attestations", "variant_attestation_signatures",
                    "variant_public_keys", "variant_validation_evidence")},
                variant_phase_receipts={target: {phase: capture(path) for phase, path in phases.items()}
                                        for target, phases in inputs["variant_phase_receipts"].items()},
                adapter_receipts=[{**record, "receipt": capture(record["receipt"])}
                                  for record in inputs["adapter_receipts"]],
                keyring=keyring, keys_directory=keys,
                variant_keyring=keyring, variant_keys_directory=keys,
            )

    @staticmethod
    def _verify_release_attested_contract(
        archive: Path,
        envelope: dict[str, Any],
        candidate: _RemoteCandidate,
        index: dict[str, Any],
    ) -> None:
        catalog = candidate.catalog
        if (
            catalog.contract_attestation is None
            or catalog.contract_attestation_signature is None
            or catalog.contract_public_key is None
            or catalog.keyring is None
            or catalog.keys_directory is None
        ):
            raise ValueError("Release Contract reuse lacks its detached release attestation")
        metadata = envelope
        if envelope["receipt"]["phase"] != "metadata":
            entries = [entry for entry in index["entries"] if (
                entry["product"], entry["component"], entry["phase"], entry["target"], entry["productVersion"]
            ) == ("contract", "contract", "metadata", "common", envelope["receipt"]["productVersion"])]
            if len(entries) != 1 or catalog.objects.get(entries[0]["buildKey"]) is None:
                raise ValueError("Release Contract phase reuse requires its indexed metadata object")
            entry = entries[0]
            archive = catalog.objects[entry["buildKey"]]
            metadata = verify_object(archive, build_key=entry["buildKey"], receipt_sha256=entry["receiptSha256"])
            metadata["receiptSha256"] = entry["receiptSha256"]
            _verify_index_receipt(entry, metadata)
        with tempfile.TemporaryDirectory(prefix="release-contract-reuse-") as temporary:
            stage = Path(temporary).resolve() / "stage"
            restore_object(
                archive,
                stage,
                build_key=metadata["receipt"]["buildKey"],
                receipt_sha256=metadata["receiptSha256"],
                object_sha256=metadata["objectSha256"],
            )
            receipt_path = stage.parent / "metadata-receipt.json"
            receipt_path.write_bytes(metadata["receiptBytes"])
            release_attested_contract_admission(
                IndexEntrySource(envelope["receiptBytes"], candidate.entry["artifactName"]),
                payload=stage / f"outputs/codex-agent-contract-{envelope['receipt']['productVersion']}.zip",
                metadata_receipt=receipt_path,
                attestation=catalog.contract_attestation,
                signature=catalog.contract_attestation_signature,
                public_key=catalog.contract_public_key,
                keyring=catalog.keyring,
                keys_directory=catalog.keys_directory,
            )

    def _local_lookup(self, plan: dict[str, Any]) -> _LookupResult:
        if self._local is None:
            return _LookupResult(None, "local-missing")
        candidates = self._local.candidates.get(plan["buildKey"], ())
        if not candidates:
            return _LookupResult(None, "local-missing")
        saw_corrupt = False
        for candidate in candidates:
            result = restore_local_object(
                self._local.cache_root,
                plan["buildKey"],
                candidate.receipt_sha256,
                candidate.destination,
            )
            if result["status"] == "miss":
                if result["reason"] == "local-corrupt":
                    saw_corrupt = True
                elif result["reason"] != "local-missing":
                    raise ReuseLookupError("Local restore returned an unsupported miss")
                continue
            if result["status"] != "hit" or result["reason"] != "local-hit":
                raise ReuseLookupError("Local restore returned an unsupported result")
            envelope = {
                "receipt": result["receipt"],
                "receiptBytes": result["receiptBytes"],
                "receiptSha256": candidate.receipt_sha256,
                "objectSha256": result["objectSha256"],
            }
            try:
                _validate_envelope(envelope, expected_plan=plan)
            except (TypeError, ValueError) as error:
                raise ReuseLookupError("Local restored object is incompatible with the plan") from error
            identity = _identity(envelope["receipt"])
            if identity.product == "contract" and identity.phase in {"binary", "metadata"}:
                self._contract_stages[(plan["buildKey"], candidate.receipt_sha256)] = candidate.destination
            return _LookupResult(envelope, None, {
                "kind": "local",
                "cacheRelativePath": object_relative_path(
                    plan["buildKey"],
                    candidate.receipt_sha256,
                ),
            })
        return _LookupResult(None, "local-corrupt" if saw_corrupt else "local-missing")

    def lookup(self, source: str, plan: dict[str, Any]) -> _LookupResult:
        if source == "local":
            return self._local_lookup(plan)
        if source not in self._remote:
            raise ValueError(f"Unsupported lookup source: {source}")
        return self._remote_lookup(source, plan)

    def capture(self, source: str, plan: dict[str, Any], destination: Path) -> _LookupResult:
        """Restore exact authenticated remote bytes while this catalog session is live."""
        if source == "local":
            raise ValueError("Local cache capture uses its existing verified restore path")
        found = self.lookup(source, plan)
        if found.envelope is None:
            return found
        if found.object_path is None:
            raise ValueError("Authenticated product lookup lacks its original object")
        restored = restore_object(
            found.object_path, destination,
            build_key=plan["buildKey"], receipt_sha256=found.envelope["receiptSha256"],
            object_sha256=found.envelope["objectSha256"],
        )
        if restored["receiptBytes"] != found.envelope["receiptBytes"]:
            raise ValueError("Captured product receipt changed after index lookup")
        return found

    def _restore_contract_stage(self, archive: Path, envelope: dict[str, Any]) -> Path:
        if self._restore_root is None:
            raise ValueError("Contract reuse requires a fixed restore root")
        key = (envelope["receipt"]["buildKey"], envelope["receiptSha256"])
        existing = self._contract_stages.get(key)
        if existing is not None:
            return existing
        destination = self._restore_root / "contract-stages" / key[0].removeprefix("sha256:") / key[1].removeprefix("sha256:")
        restore_object(
            archive,
            destination,
            build_key=key[0],
            receipt_sha256=key[1],
            object_sha256=envelope["objectSha256"],
        )
        self._contract_stages[key] = destination
        return destination

    def register_contract_stage(
        self,
        archive: Path,
        envelope: dict[str, Any],
    ) -> None:
        self._restore_contract_stage(archive, envelope)

    def contract_stage(self, envelope: dict[str, Any]) -> Path:
        key = (envelope["receipt"]["buildKey"], envelope["receiptSha256"])
        try:
            return self._contract_stages[key]
        except KeyError as error:
            raise ValueError("Authenticated Contract metadata stage was not restored") from error


def _dependency_closure(requested: Iterable[PhaseInstanceId], *, sdk_runtime_external: bool = False) -> tuple[PhaseInstanceId, ...]:
    closure: set[PhaseInstanceId] = set()

    def add(instance: PhaseInstanceId) -> None:
        if not isinstance(instance, PhaseInstanceId) or instance not in PHASE_INSTANCE_IDS:
            raise ValueError(f"Unknown requested phase instance: {instance}")
        if instance in closure:
            return
        closure.add(instance)
        for dependency in phase_instance_dependencies(instance):
            if sdk_runtime_external and instance.product == "sdk" and dependency.product == "runtime":
                continue
            add(dependency)

    for instance in requested:
        add(instance)
    return tuple(sorted(closure))


def _absolute_path(value: Any, label: str) -> Path:
    path = Path(require_string(value, label))
    if not path.is_absolute():
        raise ValueError(f"{label} must be absolute")
    return path


def _artifact_path(root: Path, value: Any, label: str) -> Path:
    relative = require_relative_path(value, label)
    return root.joinpath(*PurePosixPath(relative).parts)


def _request_identity(value: Any, label: str) -> PhaseInstanceId:
    record = require_exact_keys(value, _IDENTITY_KEYS, label)
    instance = PhaseInstanceId(
        require_string(record["product"], f"{label}.product"),
        require_string(record["component"], f"{label}.component"),
        require_string(record["phase"], f"{label}.phase"),
        require_string(record["target"], f"{label}.target"),
    )
    if instance not in PHASE_INSTANCE_IDS:
        raise ValueError(f"{label} is not a registered phase instance: {instance}")
    return instance


def _request_identities(value: Any, label: str) -> tuple[PhaseInstanceId, ...]:
    instances = tuple(
        _request_identity(member, f"{label}[{index}]")
        for index, member in enumerate(require_array(value, label))
    )
    if not instances or instances != tuple(sorted(set(instances))):
        raise ValueError(f"{label} must be nonempty, sorted, and unique")
    return instances


def _optional_artifact_path(root: Path, value: Any, label: str) -> Path | None:
    return None if value is None else _artifact_path(root, value, label)


def _contract_evidence(root: Path, value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    label = "reuse-wave request.contractEvidence"
    evidence = require_exact_keys(value, _CONTRACT_EVIDENCE_KEYS, label)
    return {
        "attestation": _artifact_path(root, evidence["attestation"], f"{label}.attestation"),
        "attestationSignature": _artifact_path(
            root,
            evidence["attestationSignature"],
            f"{label}.attestationSignature",
        ),
        "publicKey": _artifact_path(root, evidence["publicKey"], f"{label}.publicKey"),
        "expectedTrustDomain": require_string(
            evidence["expectedTrustDomain"],
            f"{label}.expectedTrustDomain",
        ),
        "keyring": _optional_artifact_path(root, evidence["keyring"], f"{label}.keyring"),
        "keysDirectory": _optional_artifact_path(
            root,
            evidence["keysDirectory"],
            f"{label}.keysDirectory",
        ),
    }


def _remote_catalog(root: Path, value: Any, label: str) -> RemoteCatalog:
    catalog = require_exact_keys(value, _REMOTE_CATALOG_KEYS, label)
    object_records = require_array(catalog["objects"], f"{label}.objects")
    objects: dict[str, Path | None] = {}
    previous: str | None = None
    for index, member in enumerate(object_records):
        record = require_exact_keys(
            member,
            {"buildKey", "objectPath"},
            f"{label}.objects[{index}]",
        )
        build_key = require_sha256(record["buildKey"], f"{label}.objects[{index}].buildKey")
        if previous is not None and build_key <= previous:
            raise ValueError(f"{label}.objects must be sorted and unique by buildKey")
        previous = build_key
        objects[build_key] = _optional_artifact_path(
            root,
            record["objectPath"],
            f"{label}.objects[{index}].objectPath",
        )
    return RemoteCatalog(
        manifest=_artifact_path(root, catalog["manifest"], f"{label}.manifest"),
        signature=_artifact_path(root, catalog["signature"], f"{label}.signature"),
        objects=objects,
        public_key=_optional_artifact_path(root, catalog["publicKey"], f"{label}.publicKey"),
        keyring=_optional_artifact_path(root, catalog["keyring"], f"{label}.keyring"),
        keys_directory=_optional_artifact_path(
            root,
            catalog["keysDirectory"],
            f"{label}.keysDirectory",
        ),
        contract_attestation=_optional_artifact_path(
            root, catalog["contractAttestation"], f"{label}.contractAttestation",
        ),
        contract_attestation_signature=_optional_artifact_path(
            root,
            catalog["contractAttestationSignature"],
            f"{label}.contractAttestationSignature",
        ),
        contract_public_key=_optional_artifact_path(
            root, catalog["contractPublicKey"], f"{label}.contractPublicKey",
        ),
    )


def _local_catalog(restore_root: Path, value: Any) -> LocalCatalog | None:
    if value is None:
        return None
    local = require_exact_keys(
        value,
        {"cacheRoot", "candidates"},
        "reuse-wave request.catalogs.local",
    )
    cache_root = _absolute_path(local["cacheRoot"], "reuse-wave request.catalogs.local.cacheRoot")
    candidates: dict[str, list[LocalCandidate]] = {}
    ordered = []
    for index, member in enumerate(require_array(
        local["candidates"],
        "reuse-wave request.catalogs.local.candidates",
    )):
        label = f"reuse-wave request.catalogs.local.candidates[{index}]"
        record = require_exact_keys(
            member,
            {"buildKey", "receiptSha256"},
            label,
        )
        build_key = require_sha256(record["buildKey"], f"{label}.buildKey")
        receipt_sha256 = require_sha256(record["receiptSha256"], f"{label}.receiptSha256")
        destination = restore_root / build_key.removeprefix("sha256:") / receipt_sha256.removeprefix("sha256:")
        identity = (build_key, receipt_sha256)
        ordered.append(identity)
        candidates.setdefault(build_key, []).append(LocalCandidate(receipt_sha256, destination))
    if ordered != sorted(set(ordered)):
        raise ValueError("reuse-wave request.catalogs.local.candidates must be sorted and unique")
    return LocalCatalog(cache_root, {
        build_key: tuple(values) for build_key, values in candidates.items()
    })


def _native_evidence_paths(root, value):
    record = require_exact_keys(value, NATIVE_RUNTIME_EVIDENCE_KEYS, "native Runtime evidence")
    target = require_string(record["target"], "native Runtime target")
    if target not in NATIVE_TARGETS:
        raise ValueError("Native Runtime evidence target is unsupported")
    phases = require_exact_keys(record["phaseReceipts"], {"binary", "package", "validation", "metadata"},
                                "native Runtime phase receipts")
    return {
        "target": target,
        "phaseReceipts": {phase: str(_artifact_path(root, path, f"native Runtime {phase} receipt"))
                          for phase, path in phases.items()},
        **{name: None if record[name] is None and name in {"keyring", "keysDirectory"} else
           str(_artifact_path(root, record[name], f"native Runtime {name}"))
           for name in NATIVE_RUNTIME_EVIDENCE_KEYS - {"target", "phaseReceipts"}},
    }


def _native_comparison_records(root, value):
    records = {}
    for member in require_array(value, "native Runtime comparison evidence"):
        record = require_exact_keys(member, {"receiptSha256", "contractEvidence", "runtimeEvidence"},
                                    "native Runtime comparison evidence")
        digest = require_sha256(record["receiptSha256"], "native Runtime comparison receipt digest")
        if digest in records:
            raise ValueError("Duplicate native Runtime comparison receipt")
        contract = require_exact_keys(record["contractEvidence"], _CONTRACT_EVIDENCE_KEYS | {"stageRoot", "phaseReceipt"},
                                      "native comparison Contract evidence")
        evidence = _contract_evidence(root, {key: contract[key] for key in _CONTRACT_EVIDENCE_KEYS})
        evidence.update({key: _artifact_path(root, contract[key], f"comparison Contract {key}")
                         for key in ("stageRoot", "phaseReceipt")})
        records[digest] = ({key: str(value) if isinstance(value, Path) else value for key, value in evidence.items()},
                           _native_evidence_paths(root, record["runtimeEvidence"]))
    if list(records) != sorted(records):
        raise ValueError("Native Runtime comparison receipts must be sorted")
    return records


def _native_comparison_provider(root, value, *, keyring=None, keys_directory=None):
    records = _native_comparison_records(root, value)
    if (keyring is None) != (keys_directory is None):
        raise ValueError("Native release comparison requires both caller-pinned trust paths")

    def verify(entry, _verified_object):
        pair = records.get(entry["receiptSha256"])
        if pair is None:
            raise ValueError("Native Runtime comparison lacks original K/R evidence")
        contract, runtime = pair
        if contract["expectedTrustDomain"] == "release":
            if keyring is None:
                raise ValueError("Release native comparison requires a caller-pinned product keyring")
            pinned = {"keyring": str(keyring), "keysDirectory": str(keys_directory)}
            contract, runtime = {**contract, **pinned}, {**runtime, **pinned}
        if runtime["target"] != entry["target"]:
            raise ValueError("Native Runtime comparison target differs from index")
        receipt = validate_phase_receipt(load_canonical_json_bytes(read_regular_file_bytes(
            Path(contract["phaseReceipt"]), max_bytes=16 * 1024 * 1024, reject_symlink_parents=True)))
        projection = _contract_projection_from_request_components(
            {"contract": receipt["productVersion"]}, contract, ("common", entry["target"]))
        return _native_runtime_projection_from_record(runtime, projection,
            Path(contract["stageRoot"]) / projection.receipt_value()["bundlePath"], contract["expectedTrustDomain"])

    return verify if records else None


@contextmanager
def _current_native_runtime_projections(request, available, contract_evidence):
    """Consume the selected full signed carrier, not metadata-only authority."""
    aggregate = PhaseInstanceId("runtime", "runtime-aggregate", "metadata", "aggregate")
    selected = [item for item in available if _identity(item["receipt"]) == aggregate]
    if not selected or contract_evidence is None or contract_evidence["expectedTrustDomain"] != "release":
        yield None
        return
    if len(selected) != 1:
        raise ValueError("Current native projection requires one selected aggregate")
    original = selected[0]
    records = [record for record in request.get("runtimeAggregateReleaseEvidence", [])
               if record["receiptSha256"] == original["receiptSha256"]]
    if not records:
        yield None
        return
    if len(records) != 1:
        raise ValueError("Current native projection has ambiguous aggregate evidence")
    from .runtime_aggregate_handoff import verified_runtime_aggregate_handoff
    carrier = _artifact_path(Path(request["artifactRoot"]), records[0]["handoffRoot"],
                             "Current native aggregate handoff")
    with verified_runtime_aggregate_handoff(carrier, keyring=contract_evidence["keyring"],
            keys_directory=contract_evidence["keysDirectory"]) as verified:
        if verified["receiptBytes"][aggregate] != original["receiptBytes"]:
            raise ValueError("Current native aggregate differs from its selected original receipt")
        yield verified["nativeRuntimeProjections"]


def _phase_git_inventories(root, revision, instances):
    """Read exact shared Git inputs once; return independent per-phase records."""
    if type(revision) is not str or _GIT_OBJECT_ID.fullmatch(revision) is None:
        raise ValueError("Repository revision must be an exact lowercase Git object ID")
    instances = tuple(instances)
    if any(instance not in PHASE_INSTANCE_IDS for instance in instances):
        raise ValueError("Unknown product phase instance")
    owned = {instance: [] for instance in instances}
    try:
        entries = tree_entries(Path(root), revision)
        for path in _normalized_paths(path for path, _ in entries):
            selected = _inventory_owners(path)
            for instance in (owned if selected is None else owned.keys() & selected):
                owned[instance].append(path)
        records = git_file_inventory(root, revision,
            sorted({path for paths in owned.values() for path in paths}))
    except subprocess.CalledProcessError as error:
        raise ValueError("Repository revision cannot be inventoried") from error
    by_path = {record["relativePath"]: record for record in records}
    tree = dict(entries)
    return {instance: metadata_recipe_inventory([dict(by_path[path]) for path in paths], tree=tree)
            for instance, paths in owned.items()}


@verification_scoped
def plan_reuse_wave(
    value: Any,
    *,
    build_plan_consumer: Callable[[PhaseInstanceId, dict[str, Any]], None] | None = None,
    sdk_runtime_consumer: Callable[[dict[str, Any]], None] | None = None,
    authenticated_lookup_consumer: Callable[[LookupSession], None] | None = None,
    sdk_apple_package_admission: ApplePackageAdmission | None = None,
    sdk_apple_package_admission_factory: Callable[[dict[str, Any]], ApplePackageAdmission] | None = None,
    sdk_facade_metadata_admission: FacadeMetadataAdmission | None = None,
    sdk_android_metadata_admission: AndroidMetadataAdmission | None = None,
    sdk_javascript_validation_projection_provider=None,
    sdk_javascript_index_projection=None,
    completed_native_runtime_projection_provider=None,
    completed_sdk_validation_projection_provider=None,
    completed_frozen=None,
) -> dict[str, Any]:
    """Decode one strict control request and delegate all resolution to advance_reuse."""
    if sdk_runtime_consumer is not None and not callable(sdk_runtime_consumer):
        raise ValueError("SDK Runtime consumer must be callable")
    if authenticated_lookup_consumer is not None and not callable(authenticated_lookup_consumer):
        raise ValueError("Authenticated lookup consumer must be callable")
    request = require_exact_keys(
        value,
        {
            "schemaVersion",
            "requestType",
            "repository",
            "pullRequest",
            "repositoryRoot",
            "repositoryRevision",
            "artifactRoot",
            "requested",
            "versions",
            "phaseAuthorities",
            "contractEvidence",
            "runtimeValidationEvidence",
            "availableObjects",
            "catalogs",
        } | ({key for key in ("nativeRuntimeEvidence", "nativeRuntimeComparisonEvidence", "adapterRuntimeComparisonEvidence",
                             "sdkValidationEvidence", "sdkValidationTooling", "runtimeAggregateReleaseEvidence",
                             "sdkAppleValidationEvidence", "sdkAppleValidationPolicy",
                             "sdkRuntimeSource", "nativeRuntimeProjectionSource") if key in value}
             if type(value) is dict else set()),
        "reuse-wave request",
    )
    if require_integer(request["schemaVersion"], "reuse-wave request.schemaVersion", 1) != 1:
        raise ValueError("Unsupported reuse-wave request schemaVersion")
    if request["requestType"] != "reuse-wave":
        raise ValueError("Unsupported plan requestType")
    if ("nativeRuntimeProjectionSource" in request
            and request["nativeRuntimeProjectionSource"] != "selected-aggregate"):
        raise ValueError("Unsupported native Runtime projection source")
    repository_root = _absolute_path(request["repositoryRoot"], "reuse-wave request.repositoryRoot")
    artifact_root = _absolute_path(request["artifactRoot"], "reuse-wave request.artifactRoot")
    # External transport only: validate paths without introducing producer or
    # signing identity into phase inputs. Selected-caller admission grants trust.
    if "runtimeAggregateReleaseEvidence" in request:
        from .runtime_aggregate_inputs import rebase_runtime_aggregate_release_records
        rebase_runtime_aggregate_release_records(request["runtimeAggregateReleaseEvidence"], artifact_root, artifact_root)
    native_originals = _native_comparison_records(artifact_root, request.get("nativeRuntimeComparisonEvidence", []))
    adapter_originals = decode_adapter_comparison_records(
        artifact_root, request.get("adapterRuntimeComparisonEvidence", []))
    revision = require_string(request["repositoryRevision"], "reuse-wave request.repositoryRevision")
    if _GIT_OBJECT_ID.fullmatch(revision) is None:
        raise ValueError("Reuse-wave repositoryRevision must be an exact lowercase Git object ID")
    sdk_originals = decode_sdk_validation_records(artifact_root, request.get("sdkValidationEvidence", []))
    from .sdk_validation_inputs import sdk_validation_provider
    sdk_comparison = sdk_validation_provider(artifact_root, request.get("sdkValidationEvidence", []),
        repository=repository_root, policy_revision=revision, tooling=request.get("sdkValidationTooling"))
    if ("sdkAppleValidationEvidence" in request) != ("sdkAppleValidationPolicy" in request):
        raise ValueError("Apple validation evidence requires explicit caller policy")
    apple_admission = None
    if "sdkAppleValidationEvidence" in request:
        apple_admission = AppleValidationAdmission(artifact_root, request["sdkAppleValidationEvidence"],
            repository=repository_root, policy_revision=revision, policy=request["sdkAppleValidationPolicy"],
            **({"completed_frozen": completed_frozen} if completed_frozen is not None else {}))
    requested = _request_identities(request["requested"], "reuse-wave request.requested")
    completed_instances = ()
    if completed_frozen is not None:
        from reuse_qualification import CompletedFrozenReuse
        if type(completed_frozen) is not CompletedFrozenReuse:
            raise ValueError("Completed reuse requires the concrete native semantic verifier")
        completed_instances = tuple(PhaseInstanceId(*(getattr(instance, field)
            for field in ("product", "component", "phase", "target")))
            for instance in completed_frozen.check_request(request))
    external_sdk_runtime = "sdkRuntimeSource" in request
    if external_sdk_runtime and request["sdkRuntimeSource"] != "released-default":
        raise ValueError("Unsupported SDK Runtime dependency source")
    closure = _dependency_closure(requested, sdk_runtime_external=external_sdk_runtime)
    sdk_dependencies = {dependency for instance in closure if instance.product == "sdk"
                        for dependency in phase_instance_dependencies(instance) if dependency.product == "runtime"}
    if external_sdk_runtime and not sdk_dependencies:
        raise ValueError("Released SDK Runtime selection requires a Runtime-consuming SDK phase")
    versions = _validated_versions(request["versions"])

    authorities: dict[PhaseInstanceId, dict[str, Any]] = {}
    ordered_authorities = []
    for index, member in enumerate(require_array(
        request["phaseAuthorities"],
        "reuse-wave request.phaseAuthorities",
    )):
        label = f"reuse-wave request.phaseAuthorities[{index}]"
        record = require_exact_keys(member, _AUTHORITY_KEYS, label)
        instance = _request_identity(
            {key: record[key] for key in _IDENTITY_KEYS},
            label,
        )
        if instance in authorities:
            raise ValueError(f"Duplicate reuse-wave phase authority: {instance}")
        authorities[instance] = record
        ordered_authorities.append(instance)
    if tuple(ordered_authorities) != tuple(sorted(ordered_authorities)):
        raise ValueError("reuse-wave request.phaseAuthorities must be sorted")
    if set(authorities) != set(closure):
        raise ValueError("Reuse-wave phase authorities must exactly match the dependency closure")

    contract_components = tuple(sorted({
        component
        for instance in closure
        for component in required_contract_components(instance)
    }))
    contract_evidence = _contract_evidence(artifact_root, request["contractEvidence"])
    if contract_evidence is not None and not contract_components:
        raise ValueError("Reuse-wave request has unexpected Contract evidence")
    expected_semantic_phases = tuple(
        instance for instance in closure if runtime_validation_dependencies(instance)
    )
    runtime_validation_evidence: dict[PhaseInstanceId, tuple[Path, ...]] = {}
    ordered_runtime_evidence = []
    for index, member in enumerate(require_array(
        request["runtimeValidationEvidence"],
        "reuse-wave request.runtimeValidationEvidence",
    )):
        label = f"reuse-wave request.runtimeValidationEvidence[{index}]"
        record = require_exact_keys(member, _RUNTIME_VALIDATION_EVIDENCE_KEYS, label)
        instance = _request_identity(
            {key: record[key] for key in _IDENTITY_KEYS}, label,
        )
        if instance not in expected_semantic_phases:
            raise ValueError(f"Runtime validation evidence is not applicable: {instance}")
        if instance in runtime_validation_evidence:
            raise ValueError(f"Duplicate Runtime validation evidence: {instance}")
        reports = tuple(
            _artifact_path(artifact_root, path, f"{label}.reports[{report_index}]")
            for report_index, path in enumerate(require_array(
                record["reports"], f"{label}.reports",
            ))
        )
        runtime_validation_evidence[instance] = reports
        ordered_runtime_evidence.append(instance)
    if tuple(ordered_runtime_evidence) != tuple(sorted(ordered_runtime_evidence)):
        raise ValueError("reuse-wave request.runtimeValidationEvidence must be sorted")
    native_targets = {dependency.target for instance in closure for dependency in native_runtime_validation_dependencies(instance)}
    native_evidence = {}
    for member in require_array(request.get("nativeRuntimeEvidence", []), "reuse-wave native Runtime evidence"):
        record = _native_evidence_paths(artifact_root, member)
        target = record["target"]
        if target not in native_targets or target in native_evidence:
            raise ValueError("Unexpected or duplicate reuse-wave native Runtime evidence target")
        native_evidence[target] = record
    if list(native_evidence) != sorted(native_evidence):
        raise ValueError("Reuse-wave native Runtime evidence targets must be sorted")
    if external_sdk_runtime and native_evidence:
        raise ValueError("Released SDK Runtime evidence must come from its selected original carrier")
    phase_inputs: dict[PhaseInstanceId, dict[str, Any]] = {}
    inventories = _phase_git_inventories(repository_root, revision, closure)
    for instance in closure:
        authority = authorities[instance]
        values = {
            "inventory": inventories[instance],
            "versions": versions,
            "toolchain_profile_digest": require_sha256(
                authority["toolchainProfileDigest"],
                f"reuse-wave authority {instance}.toolchainProfileDigest",
            ),
            "flags_digest": require_sha256(
                authority["flagsDigest"],
                f"reuse-wave authority {instance}.flagsDigest",
            ),
            "output_schema_version": require_integer(
                authority["outputSchemaVersion"],
                f"reuse-wave authority {instance}.outputSchemaVersion",
                1,
            ),
        }
        phase_inputs[instance] = values

    catalogs = require_exact_keys(
        request["catalogs"],
        {"stable", "promotedMain", "samePr", "local"},
        "reuse-wave request.catalogs",
    )
    stable_values = require_array(catalogs["stable"], "reuse-wave request.catalogs.stable")
    stable_manifests = [
        require_relative_path(
            require_exact_keys(member, _REMOTE_CATALOG_KEYS, label)["manifest"],
            f"{label}.manifest",
        )
        for index, member in enumerate(stable_values)
        for label in (f"reuse-wave request.catalogs.stable[{index}]",)
    ]
    if stable_manifests != sorted(set(stable_manifests)):
        raise ValueError("reuse-wave request.catalogs.stable must be sorted and unique by manifest")
    stable = tuple(
        _remote_catalog(artifact_root, member, f"reuse-wave request.catalogs.stable[{index}]")
        for index, member in enumerate(stable_values)
    )
    def historical_catalogs(name):
        values = catalog_sequence(catalogs[name])
        parsed = tuple(_remote_catalog(artifact_root, member,
            f"reuse-wave request.catalogs.{name}[{index}]") for index, member in enumerate(values))
        if len({catalog.manifest for catalog in parsed}) != len(parsed):
            raise ValueError("Historical catalog manifests must be unique")
        return parsed
    promoted_main, same_pr = historical_catalogs("promotedMain"), historical_catalogs("samePr")
    comparison_trust = {}
    if contract_evidence is not None and contract_evidence["expectedTrustDomain"] == "release":
        comparison_trust = {"keyring": contract_evidence["keyring"],
                            "keys_directory": contract_evidence["keysDirectory"]}
    else:
        # Catalog request trust roots are caller-pinned index authorities, unlike
        # paths inside transported native comparison evidence.
        release_catalog = next(iter((*stable, *promoted_main)), None)
        if release_catalog is not None:
            comparison_trust = {"keyring": release_catalog.keyring,
                                "keys_directory": release_catalog.keys_directory}
    native_comparison = _native_comparison_provider(
        artifact_root, request.get("nativeRuntimeComparisonEvidence", []), **comparison_trust)
    adapter_comparison = adapter_comparison_provider(
        artifact_root, request.get("adapterRuntimeComparisonEvidence", []), **comparison_trust)
    pull_request = request["pullRequest"]
    if pull_request is not None:
        pull_request = require_integer(pull_request, "reuse-wave request.pullRequest", 1)
    decoded_objects = []
    for index, member in enumerate(require_array(
        request["availableObjects"],
        "reuse-wave request.availableObjects",
    )):
        label = f"reuse-wave request.availableObjects[{index}]"
        record = require_exact_keys(member, _AVAILABLE_OBJECT_KEYS, label)
        instance = _request_identity(
            {key: record[key] for key in _IDENTITY_KEYS},
            label,
        )
        build_key = require_sha256(record["buildKey"], f"{label}.buildKey")
        receipt_sha256 = require_sha256(record["receiptSha256"], f"{label}.receiptSha256")
        object_sha256 = require_sha256(record["objectSha256"], f"{label}.objectSha256")
        if instance not in closure:
            raise ValueError(f"Available object is outside the requested dependency closure: {instance}")
        decoded_objects.append((
            instance,
            build_key,
            receipt_sha256,
            object_sha256,
            _artifact_path(artifact_root, record["objectPath"], f"{label}.objectPath"),
        ))
    available_identities = [record[0] for record in decoded_objects]
    if available_identities != sorted(set(available_identities)):
        raise ValueError("reuse-wave request.availableObjects must be sorted and unique by phase identity")

    with tempfile.TemporaryDirectory(prefix="codex-agent-reuse-wave-") as temporary, ExitStack() as captures:
        restore_root = Path(temporary).resolve()
        session = LookupSession(
            repository=require_string(request["repository"], "reuse-wave request.repository"),
            native_runtime_projection=native_comparison,
            native_runtime_evidence=native_originals,
            adapter_runtime_projection=adapter_comparison,
            adapter_runtime_evidence=adapter_originals,
            runtime_aggregate_evidence={record["receiptSha256"]: artifact_root / record["handoffRoot"]
                for record in request.get("runtimeAggregateReleaseEvidence", [])},
            sdk_validation_projection=sdk_comparison,
            sdk_javascript_index_projection=sdk_javascript_index_projection,
            pull_request=pull_request,
            restore_root=restore_root / "remote",
            stable=stable,
            promoted_main=promoted_main,
            same_pr=same_pr,
            local=_local_catalog(restore_root / "local", catalogs["local"]),
        )
        sdk_runtime_options = {}
        sdk_native_evidence = {}
        if external_sdk_runtime:
            selected = captures.enter_context(session.sdk_default_runtime(
                repository_root=repository_root, repository_revision=revision, sdk_version=versions["sdk"]))
            originals = selected["handoff"]["originalPhases"]
            if not sdk_dependencies <= originals.keys():
                raise ValueError("Released SDK Runtime lacks exact original phase dependencies")
            sdk_envelopes = []
            for identity in sorted(sdk_dependencies):
                original = originals[identity]
                stored = store_local_object(original["stage"], original["receiptPath"], restore_root / "sdk-default")
                sdk_envelopes.append({"receipt": original["receipt"],
                    "receiptBytes": selected["handoff"]["receiptBytes"][identity],
                    "receiptSha256": stored["receiptSha256"], "objectSha256": stored["objectSha256"]})
            sdk_runtime_options = {"sdk_runtime_receipts": sdk_envelopes,
                                   "sdk_default_runtime_version": selected["envelope"]["receipt"]["productVersion"]}
            sdk_native_evidence = selected["handoff"]["nativeRuntimeEvidence"]
        def verify_available(record):
            instance, build_key, receipt_sha256, object_sha256, object_path = record
            if completed_frozen is not None:
                envelope = completed_frozen.envelope({
                    **{field: getattr(instance, field) for field in _IDENTITY_KEYS},
                    "buildKey": build_key, "receiptSha256": receipt_sha256, "objectSha256": object_sha256})
                if envelope is not None:
                    return envelope
            verified = verify_object(
                object_path,
                build_key=build_key,
                receipt_sha256=receipt_sha256,
                object_sha256=object_sha256,
            )
            receipt = verified["receipt"]
            if _identity(receipt) != instance:
                raise ValueError("Available object identity does not match its request record")
            envelope = {
                "receipt": receipt,
                "receiptBytes": verified["receiptBytes"],
                "receiptSha256": receipt_sha256,
                "objectSha256": object_sha256,
            }
            return envelope

        available = bounded_verify(verify_available, decoded_objects)
        deferred_contract = (completed_frozen.deferred_objects(include_contract=True)
            if completed_frozen is not None and (contract_evidence is None or
                (contract_evidence["attestation"].parent / "contract-manifest.json").exists()) else ())
        for record, envelope in zip(decoded_objects, available, strict=True):
            instance, build_key, receipt_sha256, object_sha256, object_path = record
            if (instance.product == "contract" and instance.phase in {"binary", "metadata"}
                    and envelope["objectSha256"] not in deferred_contract):
                session.register_contract_stage(object_path, envelope)

        master_projection: VerifiedContractProjection | None = None
        master_contract_stage: Path | None = None

        def contract_projection_provider(
            instance: PhaseInstanceId,
            envelope: dict[str, Any],
        ) -> VerifiedContractProjection:
            nonlocal master_projection, master_contract_stage
            if contract_evidence is None:
                raise ValueError("Contract-consuming reuse requires authenticated Contract evidence")
            if master_projection is None:
                if (completed_frozen is not None and
                        (contract_evidence["attestation"].parent / "contract-manifest.json").exists()):
                    master_projection = completed_frozen.contract_projection(contract_evidence,
                        version=versions["contract"], components=contract_components,
                        receipt_bytes=envelope["receiptBytes"])
                else:
                    master_contract_stage = session.contract_stage(envelope)
                    master_projection = verify_contract_component_projection(
                        master_contract_stage,
                        envelope["receiptBytes"],
                        contract_evidence["attestation"],
                        contract_evidence["attestationSignature"],
                        contract_evidence["publicKey"],
                        expected_trust_domain=contract_evidence["expectedTrustDomain"],
                        expected_contract_version=versions["contract"],
                        required_components=contract_components,
                        keyring=contract_evidence["keyring"],
                        keys_directory=contract_evidence["keysDirectory"],
                    )
            return master_projection.restrict(required_contract_components(instance))

        consumed_runtime_validation_evidence: set[PhaseInstanceId] = set()
        consumed_native_evidence: set[str] = set()
        native_projection_cache: dict[tuple[str, str], VerifiedNativeRuntimeProjection] = {}
        current_native_projections, current_native_checked = None, False

        def sdk_projection_provider(instance, envelopes, package):
            if sdk_comparison is None or any(envelope["receiptSha256"] not in sdk_originals for envelope in envelopes):
                return (completed_sdk_validation_projection_provider(instance, envelopes, package)
                        if completed_sdk_validation_projection_provider is not None else None)
            return tuple(sdk_comparison({**envelope["receipt"], "receiptSha256": envelope["receiptSha256"]})
                         for envelope in envelopes)

        def native_runtime_projection_provider(instance, envelopes, projection):
            nonlocal current_native_projections, current_native_checked
            targets = [dependency.target for dependency in native_runtime_validation_dependencies(instance)]
            selected = [(sdk_native_evidence.get(target) if external_sdk_runtime and instance.product == "sdk" else None)
                        or native_evidence.get(target) or native_originals.get(envelope["receiptSha256"], (None, None))[1]
                        for target, envelope in zip(targets, envelopes, strict=True)]
            if any(record is None for record in selected):
                completed = (completed_native_runtime_projection_provider(instance, envelopes, projection)
                        if not external_sdk_runtime and completed_native_runtime_projection_provider is not None else None)
                # Old saved requests must replay their original wait decision.
                # This option selects a full reader, never grants admission.
                if (completed is not None or external_sdk_runtime
                        or request.get("nativeRuntimeProjectionSource") != "selected-aggregate"):
                    return completed
                if not current_native_checked:
                    current_native_projections = captures.enter_context(
                        _current_native_runtime_projections(request, available, contract_evidence))
                    current_native_checked = True
                if current_native_projections is None:
                    return None
                proofs = tuple(current_native_projections[target] for target in targets)
                for proof, envelope in zip(proofs, envelopes, strict=True):
                    proof.receipt_value(envelope["receipt"], projection)
                return proofs
            if master_projection is None or master_contract_stage is None or contract_evidence is None:
                raise ValueError("Native Runtime reuse lacks authenticated Contract evidence")
            # Released-default records already carry their selected catalog's
            # captured policy. Current Contract trust does not redefine Runtime
            # trust; other paths retain the existing caller-pinned Contract policy.
            if not external_sdk_runtime and contract_evidence["expectedTrustDomain"] == "release":
                selected = [{**record, "keyring": str(contract_evidence["keyring"]),
                             "keysDirectory": str(contract_evidence["keysDirectory"])} for record in selected]
            keys = [(target, envelope["receiptSha256"]) for target, envelope in zip(targets, envelopes, strict=True)]
            if any(key not in native_projection_cache for key in keys):
                verified = _native_runtime_projections_from_request(
                    instance, [envelope["receipt"] for envelope in envelopes],
                    selected, projection,
                    master_contract_stage / master_projection.receipt_value()["bundlePath"],
                    "release" if external_sdk_runtime else contract_evidence["expectedTrustDomain"],
                )
                native_projection_cache.update(zip(keys, verified, strict=True))
            consumed_native_evidence.update(targets)
            return tuple(native_projection_cache[key] for key in keys)

        def runtime_validation_projection_provider(
            instance: PhaseInstanceId,
            envelopes: tuple[dict[str, Any], ...],
        ) -> VerifiedRuntimeValidationProjection | None:
            if instance not in runtime_validation_evidence:
                return None
            consumed_runtime_validation_evidence.add(instance)
            return verify_runtime_validation_projection(
                instance,
                runtime_validation_evidence[instance],
                [envelope["receipt"] for envelope in envelopes],
            )

        result, _ = advance_reuse(
            requested,
            phase_inputs,
            available,
            session,
            repository_root=repository_root,
            repository_revision=revision,
            **sdk_runtime_options,
            contract_projection_provider=(
                contract_projection_provider if contract_components else None
            ),
            runtime_validation_projection_provider=runtime_validation_projection_provider,
            native_runtime_projection_provider=native_runtime_projection_provider,
            sdk_validation_projection_provider=sdk_projection_provider,
            sdk_javascript_validation_projection_provider=sdk_javascript_validation_projection_provider,
            sdk_apple_package_admission=sdk_apple_package_admission,
            sdk_apple_package_admission_factory=sdk_apple_package_admission_factory,
            sdk_apple_validation_admission=apple_admission,
            sdk_facade_metadata_admission=sdk_facade_metadata_admission,
            sdk_android_metadata_admission=sdk_android_metadata_admission,
            build_plan_consumer=build_plan_consumer,
            **({"completed_frozen": completed_frozen} if completed_frozen is not None else {}),
        )
        unused_evidence = set(runtime_validation_evidence) - consumed_runtime_validation_evidence - set(completed_instances)
        if unused_evidence:
            raise ValueError(
                "Runtime validation evidence was supplied before its metadata phase was ready: "
                f"{sorted(unused_evidence)[0]}"
            )
        if set(native_evidence) - consumed_native_evidence:
            raise ValueError("Native Runtime evidence was supplied before its SDK phase was ready")
        if external_sdk_runtime and sdk_runtime_consumer is not None:
            # Invocation-only capture, never serialized authority. The caller
            # publishes its private copy only after this context has exited.
            sdk_runtime_consumer(selected)
        if authenticated_lookup_consumer is not None:
            # The callback captures into private storage; no new phase is selected.
            authenticated_lookup_consumer(session)
        return result


def _plan(
    instance: PhaseInstanceId,
    phase_inputs: Mapping[PhaseInstanceId, Mapping[str, Any]],
    upstream_receipts: list[dict[str, Any]],
    repository_root: Path | None,
    repository_revision: str | None,
) -> dict[str, Any]:
    values = phase_inputs[instance]
    if not isinstance(values, Mapping):
        raise ValueError(f"Phase inputs must be a mapping: {instance}")
    keys = set(values)
    allowed = _PHASE_INPUT_KEYS | {
        "output_schema_version",
        "contract_projection",
        "runtime_validation_projection",
        "native_runtime_projections",
        "contract_execution_projection",
        "sdk_validation_projections",
        "sdk_javascript_validation_projection",
        "sdk_javascript_legacy_metadata_receipt",
    }
    if not _PHASE_INPUT_KEYS.issubset(keys) or not keys.issubset(allowed):
        raise ValueError(f"Phase inputs fields are invalid: {instance}")
    arguments = dict(values)
    needs_native_authority = (
        instance.product == "runtime"
        and instance.component in NATIVE_TARGETS
        and instance.phase == "binary"
    )
    if needs_native_authority:
        if repository_root is None or repository_revision is None:
            raise ValueError("Native Runtime reuse requires an exact repository root and revision")
    if required_toolchain_profile(instance) is not None and (
        repository_root is None or repository_revision is None
    ):
        raise ValueError("Profiled reuse requires an exact repository root and revision")
    arguments["toolchain_profile_digest"] = verified_phase_toolchain_digest(
        repository_root,
        repository_revision,
        instance,
        arguments["toolchain_profile_digest"],
    )
    arguments["flags_digest"] = verified_phase_flags_digest(
        repository_root,
        repository_revision,
        instance,
        arguments["flags_digest"],
    )
    plan = plan_phase(instance, upstream_receipts=upstream_receipts, **arguments)
    return attach_runtime_binary_identity(
        repository_root,
        repository_revision,
        instance,
        plan,
        arguments.get("contract_projection"),
    ) if needs_native_authority else plan


def advance_reuse(
    requested_instances: Iterable[PhaseInstanceId],
    phase_inputs: Mapping[PhaseInstanceId, Mapping[str, Any]],
    available_receipts: Iterable[dict[str, Any]],
    session: LookupSession,
    *,
    repository_root: Path | None = None,
    repository_revision: str | None = None,
    sdk_runtime_receipts: Iterable[dict[str, Any]] | None = None,
    sdk_default_runtime_version: str | None = None,
    contract_projection_provider: Callable[
        [PhaseInstanceId, dict[str, Any]], VerifiedContractProjection
    ] | None = None,
    runtime_validation_projection_provider: Callable[
        [PhaseInstanceId, tuple[dict[str, Any], ...]],
        VerifiedRuntimeValidationProjection | None,
    ] | None = None,
    native_runtime_projection_provider: Callable[
        [PhaseInstanceId, tuple[dict[str, Any], ...], VerifiedContractProjection],
        tuple[VerifiedNativeRuntimeProjection, ...] | None,
    ] | None = None,
    contract_execution_projection_provider: Callable[
        [dict[str, Any]], VerifiedContractExecutionProjection
    ] | None = None,
    sdk_validation_projection_provider: Callable[
        [PhaseInstanceId, tuple[dict[str, Any], ...], dict[str, Any]],
        tuple[VerifiedSdkValidationProjection, ...] | None,
    ] | None = None,
    build_plan_consumer: Callable[[PhaseInstanceId, dict[str, Any]], None] | None = None,
    sdk_apple_validation_admission: AppleValidationAdmission | None = None,
    sdk_apple_package_admission: ApplePackageAdmission | None = None,
    sdk_apple_package_admission_factory: Callable[[dict[str, Any]], ApplePackageAdmission] | None = None,
    sdk_facade_metadata_admission: FacadeMetadataAdmission | None = None,
    sdk_android_metadata_admission: AndroidMetadataAdmission | None = None,
    sdk_javascript_validation_projection_provider=None,
    completed_frozen=None,
) -> tuple[dict[str, Any], tuple[dict[str, Any], ...]]:
    """Resolve verified reuse and return only the next dependency-ready build wave.

    As with available_receipts, callers must authenticate SDK Runtime objects
    before supplying their original envelopes. They are external dependencies,
    not current-source Runtime phases or a new signature-admission mechanism.
    """
    if not isinstance(session, LookupSession):
        raise ValueError("Reuse resolution requires a LookupSession")
    if completed_frozen is not None:
        from reuse_qualification import CompletedFrozenReuse
        if type(completed_frozen) is not CompletedFrozenReuse:
            raise ValueError("Completed reuse requires the concrete native semantic verifier")
        # One condition each, so the operator can tell which one held (9.5.3 S15).
        prefix = "Completed frozen reuse requires its exact repository and empty candidate catalogs"
        if session.repository != "codex-agent-labs/codex-agent":
            raise ValueError(f"{prefix}: the session repository is {session.repository!r} "
                             "[route:completed-frozen:wrong-repository]")
        if any(session._remote.values()):
            sources = sorted(source for source, catalog in session._remote.items() if catalog)
            candidates = [candidate for source in sources for values in session._remote[source].values()
                          for candidate in values]
            indexes = sorted({candidate.index_sha256 for candidate in candidates})
            raise ValueError(f"{prefix}: remote candidate catalogs are present (sources={','.join(sources)} "
                             f"entries={len(candidates)} indexes={','.join(indexes[:3])}"
                             f"{',...' if len(indexes) > 3 else ''}) [route:completed-frozen:candidate-catalog-present]")
        if session._local is not None:
            raise ValueError(f"{prefix}: a local candidate catalog is present (sources=local) "
                             "[route:completed-frozen:candidate-catalog-present]")
        # The session is the current consumer's: bind it to the consumer's admitted
        # PR scope (PR N, or merge-queue pr-N), not to the pinned issuer PR.
        if session.pull_request != completed_frozen.admitted_pull_request():
            raise ValueError(
                "Completed frozen reuse session differs from the consumer's admitted scope [scope:consumer]")
    if sdk_apple_validation_admission is not None and type(sdk_apple_validation_admission) is not AppleValidationAdmission:
        raise ValueError("Apple validation admission requires the concrete full verifier")
    if sdk_apple_package_admission is not None and type(sdk_apple_package_admission) is not ApplePackageAdmission:
        raise ValueError("Apple package admission requires the concrete full verifier")
    if (sdk_apple_package_admission_factory is not None
            and (not callable(sdk_apple_package_admission_factory) or sdk_apple_package_admission is not None)):
        raise ValueError("Apple package admission requires one concrete source")
    for admission, expected in (
            (sdk_facade_metadata_admission, FacadeMetadataAdmission),
            (sdk_android_metadata_admission, AndroidMetadataAdmission)):
        if admission is not None and type(admission) is not expected:
            raise ValueError("SDK metadata admission requires the concrete full verifier")

    def admit_sdk(instance, envelope):
        if instance == PhaseInstanceId("sdk", "sdk-ios", "package", "ios"):
            admission = (sdk_apple_package_admission_factory(envelope)
                         if sdk_apple_package_admission_factory is not None else sdk_apple_package_admission)
            if type(admission) is not ApplePackageAdmission:
                raise ValueError("Apple package reuse lacks authenticated original evidence")
            admission.verify(envelope)
        elif (instance.product, instance.component, instance.phase) == ("sdk", "sdk-ios", "validation"):
            if sdk_apple_validation_admission is None:
                raise ValueError("Apple validation reuse lacks authenticated original evidence")
            sdk_apple_validation_admission.verify(envelope)
        elif instance == PhaseInstanceId("sdk", "sdk-ios", "metadata", "ios"):
            if sdk_apple_validation_admission is None:
                raise ValueError("Apple metadata reuse lacks authenticated original evidence")
            sdk_apple_validation_admission.verify_metadata(envelope, tuple(
                dependency_envelope(instance, dependency)
                for dependency in phase_instance_dependencies(instance)))
        elif instance in (PhaseInstanceId("sdk", "sdk-core", "metadata", "common"),
                          PhaseInstanceId("sdk", "sdk-android", "metadata", "android")):
            admission = (sdk_facade_metadata_admission if instance.component == "sdk-core"
                         else sdk_android_metadata_admission)
            if admission is None:
                raise ValueError("SDK metadata reuse lacks authenticated original evidence")
            admission.verify_metadata(envelope, tuple(
                dependency_envelope(instance, dependency)
                for dependency in phase_instance_dependencies(instance)))
    if (repository_root is None) != (repository_revision is None):
        raise ValueError("Reuse repository root and revision must be supplied together")
    if contract_projection_provider is not None and not callable(contract_projection_provider):
        raise ValueError("Contract projection provider must be callable")
    if (
        runtime_validation_projection_provider is not None
        and not callable(runtime_validation_projection_provider)
    ):
        raise ValueError("Runtime validation projection provider must be callable")
    if build_plan_consumer is not None and not callable(build_plan_consumer):
        raise ValueError("Build plan consumer must be callable")
    if native_runtime_projection_provider is not None and not callable(native_runtime_projection_provider):
        raise ValueError("Native Runtime projection provider must be callable")
    if contract_execution_projection_provider is not None and not callable(contract_execution_projection_provider):
        raise ValueError("Contract execution projection provider must be callable")
    if sdk_validation_projection_provider is not None and not callable(sdk_validation_projection_provider):
        raise ValueError("SDK validation projection provider must be callable")
    if sdk_javascript_validation_projection_provider is not None and not callable(sdk_javascript_validation_projection_provider):
        raise ValueError("JavaScript validation projection provider must be caller-owned and callable")
    resolved_repository_root = None if repository_root is None else Path(repository_root)
    if (sdk_runtime_receipts is None) != (sdk_default_runtime_version is None):
        raise ValueError("SDK Runtime dependencies require original receipts and selected default together")
    closure = _dependency_closure(requested_instances, sdk_runtime_external=sdk_runtime_receipts is not None)
    sdk_runtime: dict[PhaseInstanceId, dict[str, Any]] = {}
    if sdk_runtime_receipts is not None:
        default = require_semver(sdk_default_runtime_version, "SDK selected default Runtime")
        if "-" in default:
            raise ValueError("SDK selected default Runtime must be stable")
        required = {dependency for instance in closure if instance.product == "sdk"
                    for dependency in phase_instance_dependencies(instance) if dependency.product == "runtime"}
        if not required:
            raise ValueError("Unexpected SDK Runtime dependency selection")
        for value in sdk_runtime_receipts:
            identity, envelope = _validate_envelope(value)
            if identity not in required or identity in sdk_runtime:
                raise ValueError("SDK Runtime dependencies must be exact and unique")
            receipt = envelope["receipt"]
            if identity.component == "runtime-aggregate":
                if receipt["productVersion"] != default or receipt["inputs"]["versionIdentity"] != default:
                    raise ValueError("SDK aggregate receipt differs from selected default Runtime")
            elif _runtime_compatibility_version(receipt["productVersion"]) != _runtime_compatibility_version(default):
                raise ValueError("SDK Runtime receipt has an incompatible version identity")
            sdk_runtime[identity] = envelope
        if set(sdk_runtime) != required:
            raise ValueError("SDK Runtime selection is missing original dependency receipts")
        verify_build_key_output_consistency([value["receipt"] for value in sdk_runtime.values()])
    if not isinstance(phase_inputs, Mapping) or set(phase_inputs) != set(closure):
        raise ValueError("Phase inputs must exactly match the requested dependency closure")

    effective_inputs = {}
    for instance, values in phase_inputs.items():
        if not isinstance(values, Mapping):
            raise ValueError(f"Phase inputs must be a mapping: {instance}")
        if {"runtime_validation_projection", "contract_execution_projection", "native_runtime_projections", "sdk_validation_projections",
            "sdk_javascript_validation_projection", "sdk_javascript_legacy_metadata_receipt"} & set(values):
            raise ValueError("Callers cannot supply an execution validation projection")
        effective_inputs[instance] = dict(values)
    envelopes: dict[PhaseInstanceId, dict[str, Any]] = {}
    for value in available_receipts:
        instance, envelope = _validate_envelope(value)
        if instance not in closure:
            raise ValueError(f"Receipt envelope is outside the requested dependency closure: {instance}")
        if instance in envelopes:
            raise ValueError(f"Duplicate receipt envelope: {instance}")
        envelopes[instance] = envelope
    verify_build_key_output_consistency([value["receipt"] for value in envelopes.values()])

    resolved: dict[PhaseInstanceId, dict[str, Any]] = {}
    def dependency_envelope(
        consumer: PhaseInstanceId, dependency: PhaseInstanceId,
    ) -> dict[str, Any] | None:
        if sdk_runtime_receipts is not None and consumer.product == "sdk" and dependency.product == "runtime":
            return sdk_runtime.get(dependency)
        return resolved.get(dependency)

    states: dict[PhaseInstanceId, dict[str, Any]] = {}
    build_plans: dict[PhaseInstanceId, dict[str, Any]] = {}
    continuation_requirements: dict[PhaseInstanceId, dict[str, Any]] = {}
    while True:
        progressed = False
        ready = [
            instance for instance in closure
            if instance not in resolved
            and instance not in build_plans
            and all(dependency_envelope(instance, dependency) is not None
                    for dependency in phase_instance_dependencies(instance))
        ]
        for instance in ready:
            if completed_frozen is not None and instance in envelopes:
                completed_plan = completed_frozen.phase_plan(instance, effective_inputs[instance],
                    envelopes[instance], tuple(dependency_envelope(instance, dependency)
                        for dependency in phase_instance_dependencies(instance)))
                if completed_plan is not None:
                    resolved[instance] = envelopes[instance]
                    states[instance] = {"plan": completed_plan, "state": "retained", "source": None,
                                        "transportSource": None, "misses": []}
                    progressed = True
                    continue
            if instance == PhaseInstanceId("contract", "contract", "package", "common"):
                binary = resolved[PhaseInstanceId("contract", "contract", "binary", "common")]
                effective_inputs[instance]["contract_execution_projection"] = (
                    contract_execution_projection_provider(binary)
                    if contract_execution_projection_provider is not None else
                    verify_contract_execution_projection(
                        session.contract_stage(binary), binary["receiptBytes"],
                        expected_receipt_sha256=binary["receiptSha256"],
                    )
                )
            if (
                required_contract_components(instance)
                and "contract_projection" not in effective_inputs[instance]
                and contract_projection_provider is not None
            ):
                contract_identity = PhaseInstanceId(
                    "contract", "contract", "metadata", "common"
                )
                effective_inputs[instance]["contract_projection"] = contract_projection_provider(
                    instance,
                    resolved[contract_identity],
                )
            semantic_dependencies = runtime_validation_dependencies(instance)
            if semantic_dependencies:
                projection = (
                    None
                    if runtime_validation_projection_provider is None
                    else runtime_validation_projection_provider(
                        instance,
                        tuple(dependency_envelope(instance, dependency) for dependency in semantic_dependencies),
                    )
                )
                if projection is None:
                    continuation_requirements[instance] = {
                        "kind": "runtime-validation-evidence",
                        "product": instance.product,
                        "component": instance.component,
                        "phase": instance.phase,
                        "target": instance.target,
                        "dependencies": [{
                            "product": dependency.product,
                            "component": dependency.component,
                            "phase": dependency.phase,
                            "target": dependency.target,
                        } for dependency in semantic_dependencies],
                    }
                    continue
                effective_inputs[instance]["runtime_validation_projection"] = projection
                continuation_requirements.pop(instance, None)
            native_dependencies = native_runtime_validation_dependencies(instance)
            if native_dependencies:
                native_projections = None if native_runtime_projection_provider is None else native_runtime_projection_provider(
                    instance, tuple(dependency_envelope(instance, dependency) for dependency in native_dependencies),
                    effective_inputs[instance].get("contract_projection"),
                )
                if native_projections is None:
                    continuation_requirements[instance] = {
                        "kind": "native-runtime-validation-evidence", "product": instance.product,
                        "component": instance.component, "phase": instance.phase, "target": instance.target,
                        "dependencies": [{"product": item.product, "component": item.component,
                                          "phase": item.phase, "target": item.target} for item in native_dependencies],
                    }
                    continue
                effective_inputs[instance]["native_runtime_projections"] = native_projections
                continuation_requirements.pop(instance, None)
            sdk_dependencies = sdk_validation_dependencies(instance)
            if sdk_dependencies:
                package = resolved[PhaseInstanceId("sdk", instance.component, "package", "desktop")]
                sdk_projections = None if sdk_validation_projection_provider is None else sdk_validation_projection_provider(
                    instance, tuple(dependency_envelope(instance, dependency) for dependency in sdk_dependencies), package,
                )
                if sdk_projections is None:
                    continuation_requirements[instance] = {
                        "kind": "sdk-validation-evidence", "product": instance.product,
                        "component": instance.component, "phase": instance.phase, "target": instance.target,
                        "dependencies": [{"product": item.product, "component": item.component,
                                          "phase": item.phase, "target": item.target} for item in sdk_dependencies],
                    }
                    continue
                effective_inputs[instance]["sdk_validation_projections"] = sdk_projections
                continuation_requirements.pop(instance, None)
            javascript_dependencies = javascript_validation_dependencies(instance)
            if javascript_dependencies:
                originals = tuple(dependency_envelope(instance, dependency) for dependency in (
                    PhaseInstanceId("contract", "contract", "binary", "common"),
                    PhaseInstanceId("sdk", "javascript", "package", "node"),
                    PhaseInstanceId("sdk", "javascript", "validation", "node"),
                    PhaseInstanceId("runtime", "node-js", "validation", "node-js-binding")))
                proof = (None if sdk_javascript_validation_projection_provider is None or any(
                    original is None for original in originals) else
                    sdk_javascript_validation_projection_provider(instance, originals))
                if proof is None:
                    continuation_requirements[instance] = {
                        "kind": "sdk-javascript-validation-evidence", "product": instance.product,
                        "component": instance.component, "phase": instance.phase, "target": instance.target,
                        "dependencies": [{"product": item.product, "component": item.component,
                                          "phase": item.phase, "target": item.target}
                                         for item in javascript_dependencies],
                    }
                    continue
                effective_inputs[instance]["sdk_javascript_validation_projection"] = proof
                if instance in envelopes:
                    from .sdk_javascript_metadata import javascript_metadata_uses_raw_validation
                    original_metadata = envelopes[instance]["receipt"]
                    if javascript_metadata_uses_raw_validation(original_metadata):
                        effective_inputs[instance]["sdk_javascript_legacy_metadata_receipt"] = original_metadata
                continuation_requirements.pop(instance, None)
            plan = _plan(
                instance,
                effective_inputs,
                [dependency_envelope(instance, dependency)["receipt"] for dependency in phase_instance_dependencies(instance)],
                resolved_repository_root,
                repository_revision,
            )
            if instance in envelopes:
                try:
                    _, envelope = _validate_envelope(envelopes[instance], expected_plan=plan)
                except ValueError:
                    del envelopes[instance]
                else:
                    admit_sdk(instance, envelope)
                    resolved[instance] = envelope
                    states[instance] = {
                        "plan": plan,
                        "state": "retained",
                        "source": None,
                        "transportSource": None,
                        "misses": [],
                    }
                    progressed = True
                    continue

            misses = []
            for source in SOURCES:
                outcome = session.lookup(source, plan)
                if outcome.envelope is None:
                    misses.append({"source": source, "reason": outcome.reason})
                    continue
                admit_sdk(instance, outcome.envelope)
                envelopes[instance] = outcome.envelope
                resolved[instance] = outcome.envelope
                states[instance] = {
                    "plan": plan,
                    "state": "reused",
                    "source": source,
                    "transportSource": outcome.transport_source,
                    "misses": misses,
                }
                verify_build_key_output_consistency(
                    [member["receipt"] for member in envelopes.values()]
                )
                progressed = True
                break
            else:
                build_plans[instance] = plan
                states[instance] = {
                    "plan": plan,
                    "state": "build",
                    "source": None,
                    "transportSource": None,
                    "misses": misses,
                }
        if not progressed:
            break

    phases = []
    for instance in closure:
        state = states.get(instance)
        envelope = resolved.get(instance)
        phases.append({
            "product": instance.product,
            "component": instance.component,
            "phase": instance.phase,
            "target": instance.target,
            "buildKey": state["plan"]["buildKey"] if state is not None else None,
            "state": state["state"] if state is not None else "waiting",
            "source": state["source"] if state is not None else None,
            "transportSource": state["transportSource"] if state is not None else None,
            "receiptSha256": envelope["receiptSha256"] if envelope is not None else None,
            "objectSha256": envelope["objectSha256"] if envelope is not None else None,
            "misses": state["misses"] if state is not None else [],
        })

    matrices = {product: [] for product in MATRIX_PRODUCTS}
    for instance, plan in sorted(build_plans.items()):
        matrices[instance.product].append({
            "product": instance.product,
            "component": instance.component,
            "phase": instance.phase,
            "target": instance.target,
            "buildKey": plan["buildKey"],
        })
    full_reuse = len(resolved) == len(closure)
    if build_plan_consumer is not None:
        for instance, plan in sorted(build_plans.items()):
            build_plan_consumer(instance, dict(plan))
    return {
        "schemaVersion": 1,
        "result": "complete" if full_reuse else "build-required",
        "fullReuse": full_reuse,
        "phases": phases,
        "matrices": matrices,
        "continuationRequirements": [
            continuation_requirements[instance]
            for instance in sorted(continuation_requirements)
        ],
    }, tuple(resolved[instance] for instance in sorted(resolved))
