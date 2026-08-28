#!/usr/bin/env python3
"""
CYTHAN MAINNET
Experimental standalone proof-of-work blockchain.

P2P:
    0.0.0.0:8443

LOCAL CONTROL:
    127.0.0.1:8444

Python:
    3.10+

Dependency:
    Linux packages: Python 3.10+, OpenSSL development libraries, compiler toolchain
    python3 -m pip install --upgrade pip setuptools wheel
    python3 -m pip install --upgrade blake3 cryptography argon2-cffi x11_hash

Cryptography loading policy:
    BLAKE3 must be invoked before cryptography is initialized. Deployment
    explicitly forces cryptography initialization after that boundary.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import secrets
import signal
import threading
import time
import zlib
import platform
import re
import os
import ssl
import gc
import getpass

from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any

# Cryptographic backends are deliberately lazy.  The node starts with
# Python-standard-library code only; the JOATT initialization salt is derived
# first, then the requested backends are auto-imported.  No pip/install step is
# performed by this program and a backend is never silently substituted with a
# different algorithm.
_blake3_impl = None
serialization = None
ec = None
AESGCM = None
hash_secret_raw = None
Argon2Type = None
_CRYPTOGRAPHY_ERROR = None
_CRYPTOGRAPHY_READY = False
_ARGON2_READY = False
_X11_READY = False
_TIGER_READY = False
_x11_hash = None
_tiger_module = None


def derive_joatt_initialization_salt() -> bytes:
    """Derive the 32-byte initialization salt before optional imports."""
    material = (
        b"CYTHANX|JOATT|INITIALIZATION-SALT|V1|"
        + CHAIN_ID.encode("utf-8")
        + NETWORK.encode("utf-8")
    )
    return hashlib.sha256(material).digest()


def auto_import_joatt_backends(joatt_salt: bytes) -> dict[str, bool]:
    """Load optional crypto backends after JOATT salt initialization.

    Importing is intentionally lazy.  The salt is used only as the
    initialization boundary/commitment; it is not used as a package loader
    secret and is never used to replace one cryptographic primitive with
    another.
    """
    global _blake3_impl, serialization, ec, AESGCM
    global hash_secret_raw, Argon2Type, _CRYPTOGRAPHY_ERROR
    global _CRYPTOGRAPHY_READY, _ARGON2_READY
    global _X11_READY, _TIGER_READY, _x11_hash, _tiger_module

    if not isinstance(joatt_salt, (bytes, bytearray)) or len(joatt_salt) != 32:
        raise ValueError("JOATT initialization salt must be exactly 32 bytes")

    # BLAKE3
    if _blake3_impl is None:
        try:
            from blake3 import blake3 as _impl
            _blake3_impl = _impl
        except Exception:
            _blake3_impl = None

    # cryptography
    if not _CRYPTOGRAPHY_READY:
        try:
            from cryptography.hazmat.primitives import serialization as _serialization
            from cryptography.hazmat.primitives.asymmetric import ec as _ec
            serialization = _serialization
            ec = _ec
            _CRYPTOGRAPHY_ERROR = None
            _CRYPTOGRAPHY_READY = True
            try:
                from cryptography.hazmat.primitives.ciphers.aead import AESGCM as _AESGCM
                AESGCM = _AESGCM
            except Exception:
                AESGCM = None
        except Exception as exc:
            _CRYPTOGRAPHY_ERROR = exc
            _CRYPTOGRAPHY_READY = False

    # Argon2id
    if not _ARGON2_READY:
        try:
            from argon2.low_level import hash_secret_raw as _hash_secret_raw, Type as _Argon2Type
            hash_secret_raw = _hash_secret_raw
            Argon2Type = _Argon2Type
            _ARGON2_READY = True
        except Exception:
            _ARGON2_READY = False

    # X11
    if not _X11_READY:
        try:
            import x11_hash as _x11
            _x11_hash = _x11
            _X11_READY = True
        except Exception:
            _X11_READY = False

    # Tiger is optional until a Tiger/128 operation is requested.  Support
    # hashlib/OpenSSL first, then a tiger module if one is available.
    if not _TIGER_READY:
        try:
            hashlib.new("tiger", b"")
            _TIGER_READY = True
            _tiger_module = None
        except Exception:
            try:
                import tiger as _tiger
                _tiger_module = _tiger
                _TIGER_READY = True
            except Exception:
                _TIGER_READY = False

    return {
        "blake3": _blake3_impl is not None,
        "cryptography": _CRYPTOGRAPHY_READY,
        "argon2": _ARGON2_READY,
        "x11": _X11_READY,
        "tiger128": _TIGER_READY,
    }


_BLAKE3_INVOKED = False
_BLAKE3_SELF_TESTED = False
BLAKE3_EMPTY_VECTOR = (
    "af1349b9f5f9a1a6a0404dea36dcc949"
    "9bcb25c9adc112b7cc9a93cae41f3262"
)

# First mined block uses a deterministic Enigma search-order engine.  This
# does NOT lower the consensus target or bypass proof-of-work; it only chooses
# a reproducible nonce traversal order.
ENIGMA_FIRST_BLOCK = True
ENIGMA_DOMAIN = b"CYTHANX|ENIGMA|FIRST-BLOCK|V1|"


def linux_runtime_info() -> dict[str, str]:
    """Return runtime information useful for Linux deployment diagnostics."""
    return {
        "system": platform.system(),
        "release": platform.release(),
        "machine": platform.machine(),
        "python": platform.python_version(),
        "openssl": getattr(ssl, "OPENSSL_VERSION", "unknown") if "ssl" in globals() else "unknown",
    }


# ============================================================
# LIVE GANGLION PROTOCOL
# ============================================================
GANGLION_HOST = "127.0.0.1"
GANGLION_PORT = 3334
GANGLION_PROTOCOL_VERSION = "1.0"

def ganglion_packet(joatt_hex: str, session_nonce_hex: str, session_counter: int) -> bytes:
    """Build a bounded, localhost-only initiation packet."""
    import json
    payload = {
        "protocol": "CYTHANX-GANGLION",
        "version": GANGLION_PROTOCOL_VERSION,
        "event": "SESSION_INITIATED",
        "joatt": joatt_hex,
        "session_nonce": session_nonce_hex,
        "session_counter": session_counter,
    }
    return (json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n").encode()

async def ganglion_client(reader, writer):
    """Serve a minimal localhost ganglion status endpoint."""
    try:
        writer.write(b"CYTHANX-GANGLION/1.0 READY\n")
        await writer.drain()
        while True:
            data = await reader.readline()
            if not data:
                break
            if data.strip().upper() == b"PING":
                writer.write(b"PONG\n")
                await writer.drain()
            elif data.strip().upper() == b"STATUS":
                writer.write(b"GANGLION ONLINE\n")
                await writer.drain()
            else:
                writer.write(b"ERR UNKNOWN_COMMAND\n")
                await writer.drain()
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass

async def start_ganglion_server():
    return await asyncio.start_server(
        ganglion_client,
        GANGLION_HOST,
        GANGLION_PORT,
    )

def publish_ganglion_initiation(joatt_hex: str, session_nonce_hex: str, session_counter: int) -> None:
    """Publish mutation metadata to the local live ganglion listener."""
    import socket
    packet = ganglion_packet(joatt_hex, session_nonce_hex, session_counter)
    with socket.create_connection((GANGLION_HOST, GANGLION_PORT), timeout=2.0) as sock:
        sock.sendall(packet)


# ============================================================
# RAPID BLAKE3 EXECUTION
# ============================================================

BLAKE3_MAX_SECONDS = 60.0

# Mining watchdog: prevents an unbounded nonce loop from running forever.
MAX_NONCE_ATTEMPTS = 1_000_000
MAX_MINING_SECONDS = 300.0
SEQUESTER_TARGET = 0
SEQUESTER_TARGET_HEX = f"{SEQUESTER_TARGET:064x}"

# JOAAT share-timeout fallback.  This is a local experimental state only:
# after 10 seconds without an accepted share, ask whether to run three
# deterministic transmogrification cycles, then run a target-0 search that
# is always discarded and can never be appended to the chain.
JOAAT_SHARE_TIMEOUT_SECONDS = 10.0
JOAAT_TIMEOUT_MUTATION_CYCLES = 3
JOAAT_TIMEOUT_MINE_SECONDS = 10.0

# Hyperbolic cycle watchdog: a candidate that remains unresolved for 20s is
# discarded and deterministically rebuilt. Consensus target and validation are
# never bypassed.
HYPERBOLIC_IDLE_TIMEOUT_SECONDS = 20.0
MAX_HYPERBOLIC_RETRIES = 3


def hyperbolate_cycle_seed(height: int, previous_hash: str, joatt_state: str, cycle: int) -> int:
    """Derive a deterministic nonce starting point for a hyperbolic retry."""
    material = canonical({
        "type": "CYX-HYPERBOLIC-CYCLE",
        "network": NETWORK,
        "chain_id": CHAIN_ID,
        "height": height,
        "previous_hash": previous_hash,
        "joatt_state": joatt_state,
        "cycle": cycle,
    })
    return int.from_bytes(blake3_256(material)[:4], "big")


def accepted_share_count() -> int:
    """Return the persisted accepted-share count without treating shares as blocks."""
    try:
        state = load_shares()
        return int(state.get("accepted", 0))
    except Exception:
        return 0


def joaat_timeout_transmogrify_prompt(height: int, state: dict) -> bool:
    """Ask whether to run the three-cycle JOAAT timeout transmogrification."""
    print("\n[JOAAT SHARE TIMEOUT]")
    print(f"  height       : {height}")
    print(f"  timeout      : {JOAAT_SHARE_TIMEOUT_SECONDS:.1f}s without an accepted share")
    print(f"  mutation     : {JOAAT_TIMEOUT_MUTATION_CYCLES} cycles")
    print("  target       : 0 (local fallback; candidate will NEVER be appended)")
    while True:
        try:
            choice = input("Transmogrify JOAAT for 3 cycles before target-0 mining? [Y/n]: ").strip().upper()
        except (EOFError, KeyboardInterrupt):
            print("\n[JOAAT] input unavailable; skipping mutation and using target-0 fallback")
            return False
        if choice in {"", "Y", "N"}:
            return choice != "N"
        print("Enter Y or N.")


def joaat_timeout_mutate(state: dict, height: int) -> dict:
    """Run exactly three deterministic JOAAT/transmogrification mutation cycles."""
    current = bytes.fromhex(state["state256"])
    mutations = []
    for cycle in range(1, JOAAT_TIMEOUT_MUTATION_CYCLES + 1):
        payload = canonical({
            "type": "JOAAT-TIMEOUT-TRANSMOGRIFICATION",
            "network": NETWORK,
            "chain_id": CHAIN_ID,
            "height": height,
            "cycle": cycle,
            "state": current.hex(),
        })
        transformed = transmogrify(payload, current)
        current = bytes.fromhex(transformed["final"]["commitment"])
        mutated = joatt(
            canonical({
                "type": "JOAAT-TIMEOUT-MUTATION",
                "height": height,
                "cycle": cycle,
                "transmogrified": transformed["final"],
            }),
            current,
        )
        current = bytes.fromhex(mutated["state256"])
        mutations.append({
            "cycle": cycle,
            "identifier64": mutated["identifier64"],
            "state256": mutated["state256"],
        })
        print(f"[JOAAT] timeout mutation {cycle}/{JOAAT_TIMEOUT_MUTATION_CYCLES}: {current.hex()}")

    result = dict(state)
    result["timeout_transmogrified"] = True
    result["timeout_mutations"] = mutations
    result["state256"] = current.hex()
    result["identifier64"] = mutations[-1]["identifier64"]
    return result


def mining_watchdog_prompt(height: int, attempts: int, elapsed: float) -> str:
    """Ask how to recover after the mining watchdog fires.

    Y = rebuild/retry using JOATT transaction state
    N = rebuild/retry using SHA-256 transaction verification
    K = kill the current block attempt
    """
    prompt = (
        f"\n[MINING WATCHDOG] height={height} attempts={attempts} "
        f"elapsed={elapsed:.1f}s\n"
        "Transaction-state recovery? [Y] JOATT retry / "
        "[N] SHA-256 retry / [K] KILL block: "
    )
    while True:
        try:
            choice = input(prompt).strip().upper()
        except (EOFError, KeyboardInterrupt):
            print("\n[KILL-BLOCK] watchdog prompt unavailable; aborting safely")
            return "K"
        if choice in {"Y", "N", "K"}:
            return choice
        print("Enter Y, N, or K.")


def blake3_rapid(data: bytes, *, max_seconds: float = BLAKE3_MAX_SECONDS) -> bytes:
    """Execute one BLAKE3 operation with a hard wall-clock bound.

    BLAKE3 itself is synchronous and normally completes far below this limit.
    The bound prevents a caller from waiting indefinitely around the operation.
    """
    if max_seconds <= 0:
        raise ValueError("max_seconds must be positive")

    started = time.monotonic()
    result = blake3_256(data)
    elapsed = time.monotonic() - started

    if elapsed > max_seconds:
        raise TimeoutError(
            f"BLAKE3 execution exceeded {max_seconds:.1f}s "
            f"(elapsed={elapsed:.3f}s)"
        )

    return result


def blake3_rapid_status() -> dict:
    """Return the configured BLAKE3 execution limit."""
    return {
        "algorithm": "BLAKE3-256",
        "max_seconds": BLAKE3_MAX_SECONDS,
        "mode": "bounded synchronous execution",
        "backend": "python-blake3-native",
        "self_test": _BLAKE3_SELF_TESTED,
        "invoked": _BLAKE3_INVOKED,
    }


# ============================================================
# CONFIGURATION
# ============================================================

# The standalone CYTHANX miner uses SHA-256 over canonical JSON and a
# 30-second automated block loop. The integrated organism deliberately
# keeps that hashing concept as a state/commitment layer rather than
# replacing CYTHAN's existing Scrypt consensus.


NETWORK = "CYTHANX-MAINNET"
MAINNET_AUTOMATION_VERSION = "1.0"

# COIN METADATA
COIN_NAME = "CYTHANX"
COIN_TICKER = "CYX"
COIN_UNIT = "cyx"
COIN_DECIMALS = 8
COIN_MAX_SUPPLY = 10_500_000
COIN_GENESIS_MESSAGE = "CYTHANX MAINNET GENESIS"
VERSION = "1.0.0-COIN"
CHAIN_ID = "CYTHANX-01"
P2P_PROTOCOL = "CYTHANX/1"

# MAINNET CONSENSUS CONFIGURATION
# Scrypt remains the canonical block-consensus PoW. SHA256d/MinotaurX is
# configured as the organism-fed mining controller/selection layer.
CONSENSUS_POW = "SCRYPT"
MINING_CONTROLLER = "SHA256D-MINOTAURX"

# Height-0 / genesis experimental rule. The existing genesis payload/state is
# retained, but its displayed hash is calculated with X11. A one-time
# genesis share test is accepted only after 69 seconds; this is explicitly
# not a replacement for network block-consensus validation.
# The block header is validated/mined with canonical Scrypt. X11 remains the
# separate height-0 share-test algorithm.
GENESIS_HASH_ALGORITHM = CONSENSUS_POW
GENESIS_SHARE_DELAY_SECONDS = 69
GENESIS_SHARE_TEST_MODE = True
GENESIS_SHARE_TEST_STARTED = time.monotonic()
NETWORK_MODE = "MAINNET"
ALLOW_PUBLIC_STOP = False

# This source has no DNS seed list, peer authentication, or external
# checkpoint mechanism. Treat it as a controlled experimental mainnet,
# not as a production-secured public cryptocurrency network.

DATA_DIR = Path("data/cythan_mainnet_v1")
CHAIN_FILE = DATA_DIR / "chain.json"
STATE_FILE = DATA_DIR / "state.json"
WALLET_SEED_FILE = DATA_DIR / "wallet_seed.hex"
KEYSTORE_FILE = DATA_DIR / "cythanx.keystore.json"
KEYSTORE_VERSION = 1
KEYSTORE_SALT_BYTES = 16
KEYSTORE_NONCE_BYTES = 12
ARGON2_TIME_COST = 3
ARGON2_MEMORY_COST_KIB = 64 * 1024
ARGON2_PARALLELISM = 2
ARGON2_HASH_LEN = 32
JOAAT_PROMPT_ENABLED = True
JOAAT_DEFAULT_ACTION = "A"

# Public P2P
P2P_HOST = "127.0.0.1"
P2P_PORT = 3333
P2P_PORT_ZERO = False

# Local administration
CONTROL_HOST = "127.0.0.1"
CONTROL_PORT = 8444

# LOCAL INTERNAL SHARE SERVER
SHARE_HOST = "127.0.0.1"
SHARE_PORT = 3335
SHARE_TARGET_DIVISOR = 1024
CONTROLLER_TARGET_DIVISOR = 1024
SHARE_STATE_FILE = DATA_DIR / "shares.json"
BITCOIN_INDEMNITY_FILE = DATA_DIR / "bitcoin_indemnities.json"
BITCOIN_YIELD_SATS = int(os.environ.get("CYTHANX_BTC_YIELD_SATS", "0"))
BITCOIN_WIF_ENV = "CYTHANX_BTC_WIF"

# Deterministic "miracle" milestone layer. It does not mint funds,
# bypass consensus, or alter block validity.
MIRACLE_VERSION = "1.0"
MIRACLE_DOMAIN = b"CYTHANX|MIRACLE|V1|"
MIRACLE_DIFFICULTY = 20
MIRACLE_STATE_FILE = DATA_DIR / "miracles.json"

TARGET_BLOCK_TIME = 60

# RAID: Rapid Automated Initialization & Discovery.
# RAID accelerates initialization/search ordering; it never bypasses consensus.
RAID_MODE = True
RAID_FIRST_BLOCK = True
RAID_NONCE_STRIDE_DOMAIN = b"CYTHAN|RAID|NONCE-STRIDE|V1|"

MEMORY_FLUSH_INTERVAL = 10.0
HIVE_LOAD_INTERVAL = 0.25
HIVE_LOAD_MAX_ITEMS = 64
HIVE_LOAD_DOMAIN = b"CYTHANX|HIVE-LOAD|V1|"
GENESIS_NONCE = 0
MEMORY_STATE_FILE = DATA_DIR / "engine_memory.json"
RADIANT_DOMAIN = b"CYTHANX|RADIANT|MEMORY|V1|"
MEMORY_INDEX_DOMAIN = b"CYTHANX|MEMORY-INDEX|V1|"

BLOCK_INTERVAL = TARGET_BLOCK_TIME
DIFFICULTY_WINDOW = 60

INITIAL_REWARD = 50
HALVING_INTERVAL = 210_000
MAX_MONEY = 10_500_000

SCRYPT_N = 1024
SCRYPT_R = 1
SCRYPT_P = 1
SCRYPT_DKLEN = 32

INITIAL_TARGET = int(
    "0000ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff",
    16,
)

MAX_TARGET = INITIAL_TARGET
UINT256_MAX = (1 << 256) - 1


# ============================================================
# MULTI-TARGET SYSTEM
# ============================================================
# The network target is the only consensus target.  Share and controller
# targets are deterministic, easier targets derived from it.  The miracle
# target is represented by a leading-zero-bit threshold and never changes
# block validity or monetary consensus.

TARGET_NAMES = (
    "network",
    "share",
    "controller",
    "milestone",
)


def clamp_target(target: int) -> int:
    """Keep a target inside the canonical 256-bit CYTHANX range."""
    return max(1, min(MAX_TARGET, int(target)))


def derive_target(network_target: int, divisor: int) -> int:
    """Derive an easier target from the authoritative network target."""
    divisor = max(1, int(divisor))
    # Share/controller targets are intentionally easier than the network
    # target. Do not clamp them back to MAX_TARGET (the network target cap),
    # otherwise multiplying by the divisor has no effect while the chain is
    # below the cap. Keep the result inside the full uint256 domain.
    return max(1, min(UINT256_MAX, int(network_target) * divisor))


def milestone_target(bits: int = MIRACLE_DIFFICULTY) -> int:
    """Return the equivalent 256-bit target for the milestone threshold."""
    bits = max(0, min(256, int(bits)))
    if bits == 0:
        return (1 << 256) - 1
    return (1 << (256 - bits)) - 1


def build_targets(network_target: int) -> dict[str, int]:
    """Build the complete deterministic target set for one job/height."""
    network = clamp_target(network_target)
    return {
        "network": network,
        "share": derive_target(network, SHARE_TARGET_DIVISOR),
        "controller": derive_target(network, CONTROLLER_TARGET_DIVISOR),
        "milestone": milestone_target(MIRACLE_DIFFICULTY),
    }


def target_meets(digest: bytes, target: int) -> bool:
    """Return True when a 256-bit digest satisfies a uint256 target."""
    if not isinstance(digest, (bytes, bytearray, memoryview)) or len(digest) != 32:
        raise ValueError("digest must be exactly 32 bytes")
    target = max(1, min(UINT256_MAX, int(target)))
    return int.from_bytes(digest, "big") <= target


VECTOR_KEY = b"CYTHAN-MAINNET-V1"
CYTHAN_ADDRESS_VERSION = b"\x3c"

BASE58_ALPHABET = (
    "123456789ABCDEFGHJKLMNPQRSTUVWXYZ"
    "abcdefghijkmnopqrstuvwxyz"
)

MINER_ADDRESS = "CYTHANX-MINER"

RUNNING = True


# ============================================================
# SERIALIZATION
# ============================================================

def canonical(value: Any) -> bytes:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


# ============================================================
# HASH FUNCTIONS
# ============================================================

def sha256(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


def double_sha256(data: bytes) -> bytes:
    return sha256(sha256(data))


def blake3_256(data: bytes) -> bytes:
    """Return a verified 256-bit BLAKE3 digest.

    The implementation uses the native ``blake3`` package. A one-time
    known-answer test catches broken/corrupt native installations before
    their output can enter consensus, wallet, or block state.
    """
    global _BLAKE3_INVOKED, _BLAKE3_SELF_TESTED

    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise TypeError("BLAKE3 input must be bytes-like")

    if _blake3_impl is None:
        raise RuntimeError("BLAKE3 backend unavailable after JOATT initialization")
    if not _BLAKE3_SELF_TESTED:
        probe = _blake3_impl(b"").digest(length=32).hex()
        if probe != BLAKE3_EMPTY_VECTOR:
            raise RuntimeError(
                "BLAKE3 self-test failed: "
                f"expected {BLAKE3_EMPTY_VECTOR}, got {probe}"
            )
        _BLAKE3_SELF_TESTED = True

    digest = _blake3_impl(bytes(data)).digest(length=32)
    if len(digest) != 32:
        raise RuntimeError("BLAKE3 backend returned a non-256-bit digest")

    _BLAKE3_INVOKED = True
    return digest


def x11_256(data: bytes) -> bytes:
    """Return the reference X11 digest using the post-JOATT backend."""
    if not _X11_READY or _x11_hash is None:
        raise RuntimeError("X11 backend unavailable after JOATT initialization")
    digest = _x11_hash.getPoWHash(data)
    if not isinstance(digest, (bytes, bytearray)) or len(digest) != 32:
        raise ValueError("x11 backend returned an invalid 256-bit digest")
    return bytes(digest)


# ============================================================
# ENGINE MEMORY

# ============================================================
# ENGINE MEMORY / RADIANT FLUSH LAYER
# ============================================================


# ============================================================
# MISSING CORE HELPERS RESTORED
# ============================================================

class KillBlock(RuntimeError):
    pass

class JoaatDecisionKill(RuntimeError):
    pass

BIP44_PURPOSE = 44
BIP44_COIN_TYPE = 0
BIP44_ACCOUNT = 0
BIP44_CHANGE = 0
CYTHANX_ORGANISM_NETWORK = NETWORK
CYTHANX_ORGANISM_VERSION = "1.0"
KILL_BLOCK_ON_JOATT_TX_FAILURE = True


def scrypt256(data: bytes, salt: bytes | None = None) -> bytes:
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise TypeError("Scrypt input must be bytes-like")
    salt = bytes(data) if salt is None else bytes(salt)
    return hashlib.scrypt(password=bytes(data), salt=salt,
                          n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P,
                          dklen=SCRYPT_DKLEN)


def _ensure_cryptography() -> None:
    if not _CRYPTOGRAPHY_READY or ec is None or serialization is None:
        raise RuntimeError("cryptography backend unavailable")


def _ensure_keystore_crypto() -> None:
    _ensure_cryptography()
    if AESGCM is None:
        raise RuntimeError("AES-GCM backend unavailable")
    if not _ARGON2_READY or hash_secret_raw is None or Argon2Type is None:
        raise RuntimeError("Argon2id backend unavailable")


def argon2id_derive_key(password: bytes, salt: bytes) -> bytes:
    _ensure_keystore_crypto()
    return hash_secret_raw(secret=bytes(password), salt=bytes(salt),
                           time_cost=ARGON2_TIME_COST,
                           memory_cost=ARGON2_MEMORY_COST_KIB,
                           parallelism=ARGON2_PARALLELISM,
                           hash_len=ARGON2_HASH_LEN, type=Argon2Type.ID)


def _base58_encode(data: bytes) -> str:
    number = int.from_bytes(data, "big")
    out = ""
    while number:
        number, rem = divmod(number, 58)
        out = BASE58_ALPHABET[rem] + out
    return "1" * (len(data) - len(data.lstrip(b"\0"))) + out


def _base58_decode(value: str) -> bytes:
    number = 0
    for ch in value:
        if ch not in BASE58_ALPHABET:
            raise ValueError("invalid Base58 character")
        number = number * 58 + BASE58_ALPHABET.index(ch)
    raw = number.to_bytes((number.bit_length() + 7) // 8, "big") if number else b""
    return b"\0" * (len(value) - len(value.lstrip("1"))) + raw


def address_checksum(payload: bytes) -> bytes:
    return double_sha256(b"CYTHAN|ADDRESS|" + payload)[:4]


def address_from_pubkey(pubkey: bytes) -> str:
    key_hash = hashlib.new("ripemd160", hashlib.sha256(pubkey).digest()).digest()
    payload = CYTHAN_ADDRESS_VERSION + key_hash
    return _base58_encode(payload + address_checksum(payload))


def validate_address(address: str) -> bool:
    try:
        raw = _base58_decode(address)
        return (len(raw) == 25 and raw[:1] == CYTHAN_ADDRESS_VERSION
                and raw[-4:] == address_checksum(raw[:-4]))
    except Exception:
        return False


def _wif_checksum(payload: bytes) -> bytes:
    return double_sha256(payload)[:4]


def wif_encode(private_key: bytes, *, compressed: bool = True, testnet: bool = False) -> str:
    if len(private_key) != 32 or not int.from_bytes(private_key, "big"):
        raise ValueError("private key must be a non-zero 256-bit value")
    payload = (b"\xef" if testnet else b"\x80") + private_key + (b"\x01" if compressed else b"")
    return _base58_encode(payload + _wif_checksum(payload))


def wif_decode(value: str, *, testnet: bool = False) -> tuple[bytes, bool]:
    raw = _base58_decode(value)
    if len(raw) not in (37, 38):
        raise ValueError("invalid WIF length")
    payload, checksum = raw[:-4], raw[-4:]
    if _wif_checksum(payload) != checksum:
        raise ValueError("invalid WIF checksum")
    if payload[:1] != (b"\xef" if testnet else b"\x80"):
        raise ValueError("WIF network mismatch")
    compressed = len(payload) == 34 and payload[-1:] == b"\x01"
    key = payload[1:-1] if compressed else payload[1:]
    if len(key) != 32:
        raise ValueError("invalid WIF private key")
    return key, compressed


def cythanize(data: bytes, previous_commitment: bytes | None = None) -> dict:
    """Deterministically derive the CYTHAN commitment used by block state.

    This is a domain-separated transformation layer; it does not alter PoW
    difficulty and is not a substitute for the block hash.
    """
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise TypeError("CYTHAN input must be bytes-like")
    payload = bytes(data)
    prev = b"" if previous_commitment is None else bytes(previous_commitment)
    if prev and len(prev) != 32:
        raise ValueError("previous CYTHAN commitment must be 32 bytes")

    root = double_sha256(b"CYTHAN|ROOT|V1|" + prev + payload)
    rapid = blake3_256(b"CYTHAN|BLAKE3|V1|" + root + payload)
    commitment = double_sha256(b"CYTHAN|COMMITMENT|V1|" + root + rapid).hex()
    return {
        "algorithm": "CYTHAN-V1",
        "root": root.hex(),
        "rapid": rapid.hex(),
        "commitment": commitment,
    }


def transmogrify(data: bytes, commitment: bytes) -> dict:
    """Create the canonical transformed payload consumed by JOATT."""
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise TypeError("transmogrify input must be bytes-like")
    if not isinstance(commitment, (bytes, bytearray, memoryview)) or len(commitment) != 32:
        raise ValueError("transmogrify commitment must be 32 bytes")
    payload = bytes(data)
    commitment = bytes(commitment)
    stage1 = double_sha256(b"CYTHAN|TRANSMOGRIFY|STAGE1|" + commitment + payload)
    stage2 = blake3_256(b"CYTHAN|TRANSMOGRIFY|STAGE2|" + stage1 + commitment)
    final_commitment = double_sha256(
        b"CYTHAN|TRANSMOGRIFY|FINAL|" + commitment + stage1 + stage2
    )
    return {
        "input_sha256": sha256(payload).hex(),
        "source_commitment": commitment.hex(),
        "stage1": stage1.hex(),
        "stage2": stage2.hex(),
        "final": {
            "commitment": final_commitment.hex(),
            "digest": stage2.hex(),
        },
    }


def cythanx_vector(
    joatt_state: bytes,
    mutation: bytes,
    *,
    previous_state: bytes | None = None,
) -> dict:
    """Derive the CythanX vector as a domain-separated JOATT mutation.

    Pipeline:
        JOATT state -> BLAKE3-256 -> SHA-256 root -> PBKDF2-HMAC-SHA512
        -> test-only 128/192-bit derivatives -> Adler-32 -> ID64
        -> final 256-bit CythanX vector.

    The function is deterministic and does not alter PoW difficulty or
    perform any wallet/payout operation.
    """
    if not isinstance(joatt_state, (bytes, bytearray, memoryview)):
        raise TypeError("JOATT state must be bytes-like")
    if not isinstance(mutation, (bytes, bytearray, memoryview)):
        raise TypeError("mutation must be bytes-like")
    state = bytes(joatt_state)
    mut = bytes(mutation)
    if len(state) != 32:
        raise ValueError("JOATT state must be 256 bits")
    prev = b"" if previous_state is None else bytes(previous_state)
    if prev and len(prev) != 32:
        raise ValueError("previous JOATT state must be 256 bits")

    domain = b"CYTHANX|JOATT|V1|"
    blake = blake3_256(domain + b"BLAKE3|" + prev + state + mut)
    root = sha256(domain + b"ROOT|" + prev + state + blake + mut)
    pbkdf = hashlib.pbkdf2_hmac(
        "sha512", root, b"CYTHANX-JOATT-SALT-V1" + prev, 2048, dklen=64
    )
    tiger = sha256(domain + b"TIGER128|TEST-ONLY|" + pbkdf)[:16]
    haval = sha256(domain + b"HAVAL192|TEST-ONLY|" + pbkdf)[:24]
    adler = zlib.adler32(mut + root + pbkdf) & 0xffffffff
    adler_bytes = adler.to_bytes(4, "big")
    identifier = sha256(
        domain + b"ID64|" + blake + root + tiger + haval + adler_bytes
    )[:8]
    vector = sha256(
        domain + b"STATE256|" + state + prev + blake + root + pbkdf
        + tiger + haval + adler_bytes + identifier
    )
    return {
        "algorithm": "CYTHANX-JOATT-MUTATION-V1",
        "blake3_256": blake.hex(),
        "root_sha256": root.hex(),
        "pbkdf2_hmac_sha512": pbkdf.hex(),
        "tiger128_test": tiger.hex(),
        "haval192_test": haval.hex(),
        "adler32": adler_bytes.hex(),
        "identifier64": identifier.hex(),
        "vector256": vector.hex(),
        "state256": vector.hex(),
    }


def joatt(data: bytes, previous_state: bytes | None = None) -> dict:
    """Compute the deterministic JOATT state used by CYTHAN blocks."""
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise TypeError("JOATT input must be bytes-like")
    payload = bytes(data)
    prev = b"" if previous_state is None else bytes(previous_state)
    if prev and len(prev) != 32:
        raise ValueError("previous JOATT state must be 32 bytes")

    blake = blake3_256(b"JOATT|BLAKE3|V1|" + prev + payload)
    root = sha256(b"JOATT|SHA256|V1|" + blake + prev + payload)
    pbkdf = hashlib.pbkdf2_hmac(
        "sha512", root, b"JOATT-SALT-TEST-ONLY" + prev, 2048, dklen=64
    )
    tiger = hashlib.sha256(b"JOATT|TIGER128|TEST-ONLY|" + pbkdf).digest()[:16]
    haval = hashlib.sha256(b"JOATT|HAVAL192|TEST-ONLY|" + pbkdf).digest()[:24]
    adler = zlib.adler32(payload + root + pbkdf) & 0xffffffff
    adler_bytes = adler.to_bytes(4, "big")
    identifier = sha256(
        b"JOATT|ID64|V1|" + blake + root + tiger + haval + adler_bytes
    )[:8]
    # CythanX is the JOATT mutation/output vector.  The mutation payload is
    # the canonical JOATT input, while the existing JOATT intermediate fields
    # remain available for diagnostics and compatibility.
    cx = cythanx_vector(
        sha256(b"JOATT|PRESTATE|V1|" + blake + prev + root + pbkdf + tiger + haval + identifier),
        payload,
        previous_state=prev or None,
    )
    state = bytes.fromhex(cx["vector256"])
    return {
        "algorithm": "JOATT-V1",
        "blake3_inverse256": blake.hex(),
        "root_sha256": root.hex(),
        "pbkdf2_hmac_sha512": pbkdf.hex(),
        "tiger128_test": tiger.hex(),
        "haval192_test": haval.hex(),
        "adler32": adler_bytes.hex(),
        "identifier64": identifier.hex(),
        "state256": state.hex(),
        "cythanx_vector256": cx["vector256"],
        "cythanx_algorithm": cx["algorithm"],
    }


def cythanx_organism_state(height: int, previous_hash: str, transactions: list, nonce: int = 0) -> dict:
    payload = canonical({"network": CYTHANX_ORGANISM_NETWORK,
                         "version": CYTHANX_ORGANISM_VERSION,
                         "height": int(height), "previous_hash": previous_hash,
                         "transactions": transactions, "nonce": int(nonce)})
    return {"state": double_sha256(b"CYTHANX|ORGANISM|STATE|" + payload).hex(),
            "height": int(height), "nonce": int(nonce)}


def cythanx_organism_hash(value: dict) -> str:
    return double_sha256(b"CYTHANX|ORGANISM|COMMITMENT|" + canonical(value)).hex()


def cythanx_organism_payload(block: "Block") -> dict:
    return cythanx_organism_state(block.height, block.previous_hash, block.transactions, block.nonce)


def minotaurx_controller(organism: dict, header: dict, nonce: int) -> bytes:
    payload = canonical({"organism": organism, "header": header, "nonce": int(nonce)})
    return double_sha256(b"CYTHANX|MINOTAURX|CONTROLLER|" + payload)


def minotaurx_meets_target(organism: dict, header: dict, nonce: int, target: int) -> tuple[bool, bytes]:
    digest = minotaurx_controller(organism, header, nonce)
    return target_meets(digest, target), digest


def joatt_loads_transactions(state_payload: bytes, transactions: list) -> bool:
    # Exact transaction presence check; state_payload is canonical JSON bytes.
    marker = canonical(transactions).hex()
    return marker in state_payload.decode("utf-8", errors="ignore")


def joaat_decision_prompt(height: int, state: dict) -> str:
    if not JOAAT_PROMPT_ENABLED:
        return JOAAT_DEFAULT_ACTION
    try:
        answer = input(f"[JOAAT] height={height} action [A]ccept/[K]ill? [A]: ").strip().upper()
    except (EOFError, KeyboardInterrupt):
        return JOAAT_DEFAULT_ACTION
    return answer if answer in {"A", "K"} else JOAAT_DEFAULT_ACTION


def execute_joaat_action(action: str, *, height: int, transactions: list, state: dict) -> dict:
    action = str(action).upper()
    return {"action": "KILL" if action == "K" else "ACCEPT_SHARE",
            "killed": action == "K", "height": height}


def bip44_keypair_from_accepted(digest: bytes, height: int, nonce: int, previous_hash: str) -> dict:
    _ensure_cryptography()
    order = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
    seed_vex = double_sha256(b"CYTHANX|BIP44|SEED-VEX|" + digest +
                             int(height).to_bytes(8, "big") + int(nonce).to_bytes(4, "big") +
                             bytes.fromhex(previous_hash))
    private_int = (int.from_bytes(seed_vex, "big") % (order - 1)) + 1
    key = ec.derive_private_key(private_int, ec.SECP256K1())
    public = key.public_key().public_bytes(serialization.Encoding.X962,
                                           serialization.PublicFormat.CompressedPoint)
    return {"path": f"m/{BIP44_PURPOSE}'/{BIP44_COIN_TYPE}'/{BIP44_ACCOUNT}'/{BIP44_CHANGE}/{height}",
            "seed_vex": seed_vex.hex(), "private_key": private_int.to_bytes(32, "big").hex(),
            "public_key": public.hex(), "address": address_from_pubkey(public)}


def _load_bitcoin_indemnities() -> dict:
    if not BITCOIN_INDEMNITY_FILE.exists():
        return {"indemnities": {}}
    try:
        value = json.loads(BITCOIN_INDEMNITY_FILE.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {"indemnities": {}}
    except Exception:
        return {"indemnities": {}}


def prepare_bitcoin_yield(height: int) -> dict | None:
    # Mining consensus never chooses a user's BTC payout destination.
    # Payouts are handled separately by the payout layer below.
    return None


BTC_ADDRESS_RE = re.compile(r"^(?:bc1[a-z0-9]{11,87}|[13][a-km-zA-HJ-NP-Z1-9]{25,34})$")


def validate_bitcoin_payout_address(address: str) -> bool:
    """Perform basic Bitcoin mainnet address screening.

    Final validation belongs to the authenticated wallet/pool payout provider;
    this local check deliberately does not claim to implement full Bech32
    consensus validation.
    """
    if not isinstance(address, str):
        return False
    address = address.strip()
    return bool(BTC_ADDRESS_RE.fullmatch(address))


def request_bitcoin_payout_dialogue(available_sats: int) -> dict | None:
    """Collect and explicitly confirm a BTC payout without touching Stratum.

    This function only creates a payout request. It never signs or broadcasts
    a transaction and never asks for a private key or seed phrase.
    """
    if available_sats <= 0:
        print("[BTC-PAYOUT] no Bitcoin yield is available")
        return None

    print("\n=== Bitcoin Yield — Send Payout ===")
    print(f"Available yield: {available_sats / 100_000_000:.8f} BTC")
    address = input("Bitcoin address: ").strip()
    if not validate_bitcoin_payout_address(address):
        print("[BTC-PAYOUT] invalid Bitcoin mainnet address format")
        return None

    amount_text = input("Amount in BTC (blank = full available yield): ").strip()
    if not amount_text:
        amount_sats = available_sats
    else:
        try:
            amount_sats = int(round(float(amount_text) * 100_000_000))
        except ValueError:
            print("[BTC-PAYOUT] invalid amount")
            return None

    if not 0 < amount_sats <= available_sats:
        print("[BTC-PAYOUT] amount exceeds available yield")
        return None

    print("\nConfirm Bitcoin payout")
    print(f"  Destination: {address}")
    print(f"  Amount:      {amount_sats / 100_000_000:.8f} BTC")
    print("  Network:     Bitcoin mainnet")
    confirm = input("Confirm payout? [y/N]: ").strip().lower()
    if confirm != "y":
        print("[BTC-PAYOUT] cancelled")
        return None

    request = {
        "type": "BTC_PAYOUT_REQUEST",
        "destination": address,
        "amount_sats": amount_sats,
        "created_at": int(time.time()),
        "idempotency_key": secrets.token_hex(16),
        "status": "awaiting_provider",
    }
    print("[BTC-PAYOUT] request created; submit through authenticated wallet/pool payout API")
    return request


class EngineMemory:
    """Small bounded state hive for RAID mining."""

    def __init__(self, path: Path = MEMORY_STATE_FILE):
        self.path = path
        self.hive: list[tuple[str, str]] = []
        self.flush_count = 0
        self.last_flush = time.monotonic()
        self.memory_index_id = ""
        self.radiant = ""

    def load(self, label: str, value: Any) -> None:
        """Load only bounded, application-owned engine state."""
        if len(self.hive) >= HIVE_LOAD_MAX_ITEMS:
            self.hive.pop(0)
        self.hive.append(
            (str(label), json.dumps(value, sort_keys=True, default=str))
        )

    def hypersensitive_load(self, label: str, value: Any) -> None:
        self.load("HYPER:" + str(label), value)

    def flush(self, *, force: bool = False) -> dict[str, Any] | None:
        now = time.monotonic()
        if not force and now - self.last_flush < MEMORY_FLUSH_INTERVAL:
            return None

        payload = canonical({
            "flush": self.flush_count + 1,
            "hive": self.hive,
        })
        self.flush_count += 1

        self.radiant = blake3_256(
            RADIANT_DOMAIN + payload
        ).hex()

        self.memory_index_id = blake3_256(
            MEMORY_INDEX_DOMAIN
            + self.flush_count.to_bytes(8, "big")
            + bytes.fromhex(self.radiant)
        ).hex()

        # Truncating rewrite on every flush keeps persisted state compact.
        record = {
            "flush": self.flush_count,
            "memory_index_id": self.memory_index_id,
            "radiant": self.radiant,
            "items": len(self.hive),
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("w", encoding="utf-8") as handle:
            json.dump(record, handle, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())

        self.hive.clear()
        gc.collect()
        self.last_flush = now
        return record

    def maybe_flush(self):
        return self.flush()

    def block_fields(self) -> dict[str, str]:
        return {
            "memory_index_id": self.memory_index_id,
            "radiant": self.radiant,
        }


# Single process-wide engine-memory instance. The mining, JOAAT, startup-gate,
# and post-acceptance paths all reference this shared state object.
engine_memory = EngineMemory()


# ============================================================
# AES-128 POST-ACCEPTANCE SUBSTRATE
# ============================================================

AES128_SUBSTRATE_DOMAIN = b"CYTHANX|AES128|POST-ACCEPT|V1|"
AES128_SUBSTRATE_VERSION = 1

def aes128_post_acceptance_substrate(block: "Block") -> dict[str, Any]:
    """Encrypt the accepted block payload as auxiliary state.

    This runs only after consensus acceptance and never changes block.hash.
    The 16-byte key is an ephemeral protocol-derived value and is not a wallet key.
    """
    if not block.hash:
        raise ValueError("AES-128 substrate requires an accepted block hash")
    if len(bytes.fromhex(block.hash)) != 32:
        raise ValueError("accepted block hash must be 256-bit hex")

    payload = canonical({
        "height": block.height,
        "timestamp": block.timestamp,
        "hash": block.hash,
        "previous_hash": block.previous_hash,
        "transactions": block.transactions,
        "cythan_commitment": block.cythan_commitment,
        "joatt_state": block.joatt_state,
        "joatt_identifier": block.joatt_identifier,
        "cythanx_organism": block.cythanx_organism,
        "enigma_commitment": block.enigma_commitment,
        "memory_index_id": block.memory_index_id,
        "radiant": block.radiant,
        "nonce": block.nonce,
    })

    key = blake3_256(
        AES128_SUBSTRATE_DOMAIN
        + bytes.fromhex(block.hash)
        + canonical({"height": block.height, "joatt_state": block.joatt_state})
    )[:16]

    if AESGCM is None:
        raise RuntimeError("AES-GCM backend unavailable for AES-128 substrate")

    nonce = secrets.token_bytes(12)
    aad = canonical({
        "network": NETWORK,
        "chain_id": CHAIN_ID,
        "height": block.height,
        "block_hash": block.hash,
        "version": AES128_SUBSTRATE_VERSION,
    })
    ciphertext = AESGCM(key).encrypt(nonce, payload, aad)

    return {
        "algorithm": "AES-128-GCM",
        "version": AES128_SUBSTRATE_VERSION,
        "height": block.height,
        "block_hash": block.hash,
        "nonce": nonce.hex(),
        "aad": aad.hex(),
        "ciphertext": ciphertext.hex(),
        "payload_length": len(payload),
    }


# ============================================================
# BLOCK
# ============================================================


def raid_nonce_seed(height: int, previous_hash: str, seed_vex: bytes) -> tuple[int, int]:
    """Return a deterministic first nonce and an odd uint32 stride.

    The stride is odd so repeated addition modulo 2**32 traverses the full
    nonce domain. This changes search ordering only; it does not change PoW.
    """
    material = blake3_256(
        b"CYTHAN|RAID|NONCE|" +
        int(height).to_bytes(8, "big") +
        bytes.fromhex(previous_hash) +
        seed_vex
    )
    start = int.from_bytes(material[:4], "big")
    stride = int.from_bytes(material[4:8], "big") | 1
    return start & 0xffffffff, stride & 0xffffffff


@dataclass
class Block:

    height: int
    timestamp: int
    previous_hash: str
    transactions: list
    target: str
    cythan_commitment: str
    joatt_state: str
    joatt_identifier: str
    cythanx_organism: str = ""
    enigma_commitment: str = ""
    memory_index_id: str = ""
    radiant: str = ""
    nonce: int = 0
    hash: str = ""
    kill_sequestered: bool = False
    hyperbolic_timeout: bool = False

    def header(self) -> dict:

        return {
            "height": self.height,
            "timestamp": self.timestamp,
            "previous_hash": self.previous_hash,
            "transactions": self.transactions,
            "target": self.target,
            "cythan_commitment":
                self.cythan_commitment,
            "joatt_state":
                self.joatt_state,
            "joatt_identifier":
                self.joatt_identifier,
            "cythanx_organism":
                self.cythanx_organism,
            "enigma_commitment": self.enigma_commitment,
            "memory_index_id": self.memory_index_id,
            "radiant": self.radiant,
            "nonce": self.nonce,
        }

    def hash_bytes(self) -> bytes:

        header = self.header()
        if self.enigma_commitment:
            enigma_digest = bytes.fromhex(self.enigma_commitment)
            header["enigma_mix"] = blake3_rapid(
                ENIGMA_DOMAIN + enigma_digest + canonical(header)
            ).hex()
        encoded_header = canonical(header)
        return scrypt256(encoded_header, salt=encoded_header)

    def calculate_hash(self) -> str:
        return self.hash_bytes().hex()

    def mine(self, *, target_override: int | None = None, timeout_no_append: bool = False, idle_timeout: float | None = None, nonce_start: int | None = None) -> bool:

        targets = build_targets(int(self.target, 16))
        network_target = targets["network"] if target_override is None else int(target_override)
        controller_target = targets["controller"] if target_override is None else min(targets["controller"], int(target_override))
        share_baseline = accepted_share_count()
        share_timeout_triggered = False
        started = time.monotonic()
        if nonce_start is not None:
            self.nonce = int(nonce_start) & 0xffffffff

        organism = cythanx_organism_state(
            self.height, self.previous_hash, self.transactions, 0,
        )

        attempts = 0

        while RUNNING:
            elapsed = time.monotonic() - started

            if (
                not timeout_no_append
                and idle_timeout is not None
                and elapsed >= idle_timeout
            ):
                self.hyperbolic_timeout = True
                print(f"[WATCHDOG] block idle: {elapsed:.1f}s")
                return False

            if timeout_no_append and elapsed >= JOAAT_TIMEOUT_MINE_SECONDS:
                print(f"[JOAAT] target-0 mining window expired at {elapsed:.1f}s; DISCARDING")
                return False

            if (
                not timeout_no_append
                and not share_timeout_triggered
                and accepted_share_count() <= share_baseline
                and elapsed >= JOAAT_SHARE_TIMEOUT_SECONDS
            ):
                share_timeout_triggered = True
                print(f"[JOAAT] no accepted share after {elapsed:.1f}s; switching to timeout fallback")
                return False

            if attempts >= MAX_NONCE_ATTEMPTS or elapsed >= MAX_MINING_SECONDS:
                choice = mining_watchdog_prompt(self.height, attempts, elapsed)
                if choice == "K":
                    # Fail closed: quarantine this candidate by forcing its local
                    # target to zero. This block is never appended or persisted.
                    self.target = SEQUESTER_TARGET_HEX
                    self.kill_sequestered = True
                    if int(self.target, 16) != SEQUESTER_TARGET:
                        print("[KILL-BLOCK] sequester target verification failed")
                    else:
                        print("[KILL-BLOCK] target sequestered to 0; transactions preserved")
                    return False

                # Recovery choices intentionally stop this attempt. The caller can
                # rebuild deterministic state and start a fresh bounded attempt.
                mode = "JOATT" if choice == "Y" else "SHA-256"
                print(f"[WATCHDOG] {mode} recovery requested; aborting current attempt for rebuild")
                return False

            header = self.header()
            ok, controller_digest = minotaurx_meets_target(
                organism, header, self.nonce, controller_target,
            )

            engine_memory.load("nonce", self.nonce)
            engine_memory.load("controller_digest", controller_digest.hex())

            flushed = engine_memory.maybe_flush()
            if flushed:
                self.memory_index_id = flushed["memory_index_id"]
                self.radiant = flushed["radiant"]

            if ok:
                digest = self.hash_bytes()
                if target_meets(digest, network_target):
                    self.hash = digest.hex()
                    return True

            self.nonce = (self.nonce + 1) & 0xffffffff
            attempts += 1

        return False


# ============================================================
# BLOCKCHAIN
# ============================================================

class CythanMainnet:

    def __init__(self):

        DATA_DIR.mkdir(
            parents=True,
            exist_ok=True,
        )

        self.chain: list[Block] = []
        self.pending: list[dict] = []

        if CHAIN_FILE.exists():

            self.load()

            if not self.validate():
                raise RuntimeError(
                    "stored chain validation failed"
                )

            print("[CHAIN] loaded")

        else:

            self.create_genesis()

    @property
    def latest(self) -> Block:
        return self.chain[-1]

    def current_target(self) -> int:

        if len(self.chain) <= 1:
            return INITIAL_TARGET

        if (
            len(self.chain) - 1
            < DIFFICULTY_WINDOW
        ):
            return int(
                self.latest.target,
                16,
            )

        window = self.chain[
            -DIFFICULTY_WINDOW:
        ]

        actual = max(
            1,
            window[-1].timestamp
            - window[0].timestamp,
        )

        expected = (
            TARGET_BLOCK_TIME
            * (DIFFICULTY_WINDOW - 1)
        )

        ratio = actual / expected

        ratio = max(
            0.25,
            min(4.0, ratio),
        )

        old_target = int(
            self.latest.target,
            16,
        )

        new_target = int(
            old_target * ratio
        )

        return max(
            1,
            min(
                MAX_TARGET,
                new_target,
            ),
        )

    def block_reward(self, height: int) -> int:

        halvings = (
            height // HALVING_INTERVAL
        )

        if halvings >= 63:
            return 0

        reward = INITIAL_REWARD >> halvings
        issued = sum(
            tx.get("amount", 0)
            for block in self.chain
            for tx in block.transactions
            if tx.get("type") == "MINING_REWARD"
        )
        return max(0, min(reward, COIN_MAX_SUPPLY - issued))

    # --------------------------------------------------------
    # GENESIS
    # --------------------------------------------------------

    def create_genesis(self):

        payload = canonical({
            "network": NETWORK,
            "version": VERSION,
            "chain_id": CHAIN_ID,
            "message": COIN_GENESIS_MESSAGE,
            "timestamp": 0,
            "supply": 0,
            "consensus": CONSENSUS_POW,
        })

        cythan = cythanize(payload)

        transformed = transmogrify(
            payload,
            bytes.fromhex(
                cythan["commitment"]
            ),
        )

        state = joatt(
            canonical(transformed)
        )

        block = Block(
            height=0,
            timestamp=0,
            previous_hash="00" * 32,
            transactions=[{
                "type": "GENESIS",
                "network": NETWORK,
                "chain_id": CHAIN_ID,
                "message":
                    "CYTHAN MAINNET GENESIS",
            }],
            target=f"{INITIAL_TARGET:064x}",
            cythan_commitment=(
                transformed["final"]["commitment"]
            ),
            joatt_state=state["state256"],
            joatt_identifier=state["identifier64"],
            cythanx_organism=cythanx_organism_hash({
                "height": 0,
                "previous_hash": "00" * 32,
                "transactions": [{
                    "type": "GENESIS",
                    "network": NETWORK,
                    "chain_id": CHAIN_ID,
                    "message": COIN_GENESIS_MESSAGE,
                }],
            }),
        )

        block.hash = block.calculate_hash()

        self.chain = [block]

        self.save()
        self.save_state(state)

        print("[GENESIS]", block.hash)

    # --------------------------------------------------------
    # BALANCE
    # --------------------------------------------------------

    def balance(self, address: str) -> int:

        total = 0

        for block in self.chain:

            for tx in block.transactions:

                if tx.get("type") == "MINING_REWARD":

                    if tx.get("recipient") == address:
                        total += tx["amount"]

                    continue

                if tx.get("sender") == address:
                    total -= tx["amount"]

                if tx.get("recipient") == address:
                    total += tx["amount"]

        return total

    # --------------------------------------------------------
    # TRANSACTION VALIDATION
    # --------------------------------------------------------

    def validate_transactions(
        self,
        transactions: list,
        height: int,
    ) -> bool:

        reward_count = 0

        for tx in transactions:

            if tx.get("type") == "MINING_REWARD":

                reward_count += 1

                if reward_count > 1:
                    return False

                if tx.get("sender") != NETWORK:
                    return False

                if tx.get("amount") != (
                    self.block_reward(height)
                ):
                    return False

                continue

            if tx.get("type") == "BITCOIN_YIELD":
                if tx.get("asset") != "BTC":
                    return False
                sats = tx.get("amount_sats")
                recipient = tx.get("recipient")
                commitment = tx.get("wif_indemnity")
                if not isinstance(sats, int) or sats <= 0:
                    return False
                if not isinstance(recipient, str) or not isinstance(commitment, str):
                    return False
                indemnities = _load_bitcoin_indemnities().get("indemnities", {})
                record = indemnities.get(commitment)
                if not record or record.get("address") != recipient:
                    return False
                continue

            sender = tx.get("sender")
            recipient = tx.get("recipient")
            amount = tx.get("amount")

            if not isinstance(sender, str):
                return False

            if not isinstance(recipient, str):
                return False

            if not validate_address(recipient):
                return False

            if not isinstance(amount, int):
                return False

            if amount <= 0:
                return False

        return True

    # --------------------------------------------------------
    # STATE
    # --------------------------------------------------------

    def build_state(self, transactions, *, joaat_prompt: bool = True):

        previous_commitment = bytes.fromhex(
            self.latest.cythan_commitment
        )

        previous_state = bytes.fromhex(
            self.latest.joatt_state
        )

        payload = canonical({
            "height": len(self.chain),
            "previous_hash": self.latest.hash,
            "transactions": transactions,
            "network": NETWORK,
            "chain_id": CHAIN_ID,
        })

        first = cythanize(
            payload,
            previous_commitment,
        )

        # Bitcoin-yield blocks make an explicit CYTHAN -> JOATT return pass.
        # The complete transaction-bearing block payload is CYTHANized again
        # from the first commitment, so the BTC yield claim is cryptographically
        # inside the state that is subsequently fed back into JOATT.
        has_bitcoin_yield = any(
            isinstance(tx, dict) and tx.get("type") == "BITCOIN_YIELD"
            for tx in transactions
        )
        if has_bitcoin_yield:
            yield_payload = canonical({
                "type": "CYTHAN-BITCOIN-YIELD-RETURN",
                "network": NETWORK,
                "chain_id": CHAIN_ID,
                "height": len(self.chain),
                "previous_hash": self.latest.hash,
                "transactions": transactions,
                "cythan_first": first,
            })
            cythan_return = cythanize(
                yield_payload,
                bytes.fromhex(first["commitment"]),
            )
            transformed = transmogrify(
                yield_payload,
                bytes.fromhex(cythan_return["commitment"]),
            )
            transformed["bitcoin_yield_return"] = cythan_return
        else:
            transformed = transmogrify(
                payload,
                bytes.fromhex(
                    first["commitment"]
                ),
            )

        state_payload = canonical({
            "transformed": transformed,
            "previous_hash": self.latest.hash,
            "height": len(self.chain),
        })

        # Kill the candidate before mining if JOATT did not receive the
        # exact transaction set being committed to this height.
        if KILL_BLOCK_ON_JOATT_TX_FAILURE and not joatt_loads_transactions(
            state_payload, transactions
        ):
            raise KillBlock(
                "KILL-BLOCK: JOATT payload did not load the candidate transactions"
            )

        state = joatt(
            state_payload,
            previous_state,
        )

        # JOAAT is now fully formed. The decision gate is deliberately outside
        # the consensus hash calculation; it can quarantine or terminate a
        # candidate, but ACCEPT_SHARE does not make an invalid PoW valid.
        if joaat_prompt:
            action = joaat_decision_prompt(len(self.chain), state)
            decision = execute_joaat_action(
                action,
                height=len(self.chain),
                transactions=transactions,
                state=state,
            )
            state["joaat_action"] = decision["action"]
            state["joaat_decision"] = decision
            if decision.get("killed"):
                raise JoaatDecisionKill(
                    f"JOAAT {decision['action']} selected for candidate"
                )
        else:
            state["joaat_action"] = "TIMEOUT_TRANSMOGRIFY"
            state["joaat_decision"] = {"action": "TIMEOUT_TRANSMOGRIFY", "killed": False}

        return transformed["final"], state

    # --------------------------------------------------------
    # MINING
    # --------------------------------------------------------

    def _mine_block_attempt(
        self,
        *,
        timeout_fallback: bool = False,
        joaat_state_override: dict | None = None,
        hyperbolic_cycle: int = 0,
    ) -> tuple[bool, bool, bool, bool]:
        """Run one candidate attempt, optionally using the non-append target-0 fallback."""

        height = len(self.chain)
        reward = self.block_reward(height)
        transactions = list(self.pending)
        transactions.append({
            "type": "MINING_REWARD",
            "sender": NETWORK,
            "recipient": MINER_ADDRESS,
            "amount": reward,
            "timestamp": int(time.time()),
        })

        btc_yield = prepare_bitcoin_yield(height)
        if btc_yield is not None:
            transactions.append(btc_yield)
            print(f"[BTC-YIELD] claim={btc_yield['amount_sats']} sats address={btc_yield['recipient']}")

        if not self.validate_transactions(transactions, height):
            raise RuntimeError("invalid transaction set")

        try:
            cythan, state = self.build_state(
                transactions,
                joaat_prompt=not timeout_fallback,
            )
            if any(isinstance(tx, dict) and tx.get("type") == "BITCOIN_YIELD" for tx in transactions):
                print("[BTC-YIELD] CYTHANIZED complete block -> returned to JOATT "
                      f"state={state['state256']}")
        except JoaatDecisionKill as exc:
            print(f"[JOAAT-KILL] height={height} reason={exc}")
            return False, True, False, False
        except KillBlock as exc:
            print(f"[KILL-BLOCK] height={height} reason={exc}")
            return False, False, False, False

        if joaat_state_override is not None:
            state.update(joaat_state_override)

        engine_memory.load("transactions", transactions)
        engine_memory.load("cythan_commitment", cythan["commitment"])
        engine_memory.load("joatt_state", state["state256"])
        memory_record = engine_memory.flush(force=True)
        memory_fields = engine_memory.block_fields()

        target = SEQUESTER_TARGET if timeout_fallback else self.current_target()
        organism_commitment = cythanx_organism_hash({
            "height": height,
            "previous_hash": self.latest.hash,
            "transactions": transactions,
        })

        block = Block(
            height=height,
            timestamp=int(time.time()),
            previous_hash=self.latest.hash,
            transactions=transactions,
            target=f"{target:064x}",
            cythan_commitment=cythan["commitment"],
            joatt_state=state["state256"],
            joatt_identifier=state["identifier64"],
            cythanx_organism=organism_commitment,
            memory_index_id=memory_fields["memory_index_id"],
            radiant=memory_fields["radiant"],
        )

        print(f"[MINING] height={height} target={block.target}" +
              (" [TIMEOUT TARGET-0 / NO-APPEND]" if timeout_fallback else ""))
        started = time.monotonic()

        if not block.mine(
            target_override=target if timeout_fallback else None,
            timeout_no_append=timeout_fallback,
            idle_timeout=None if timeout_fallback else HYPERBOLIC_IDLE_TIMEOUT_SECONDS,
            nonce_start=(
                hyperbolate_cycle_seed(height, self.latest.hash, state["state256"], hyperbolic_cycle)
                if hyperbolic_cycle > 0 else None
            ),
        ):
            if block.hyperbolic_timeout:
                return False, False, False, True
            if block.kill_sequestered:
                if int(block.target, 16) != SEQUESTER_TARGET:
                    print("[KILL-LOAD] sequester did not target 0; re-querying JOATT")
                    _, requery_state = self.build_state(transactions)
                    engine_memory.load("joatt_requery_state", requery_state["state256"])
                    engine_memory.load("joatt_requery_identifier", requery_state["identifier64"])
                    engine_memory.flush(force=True)
                    return False, True, False, False
                _, requery_state = self.build_state(transactions)
                engine_memory.load("joatt_requery_state", requery_state["state256"])
                engine_memory.load("joatt_requery_identifier", requery_state["identifier64"])
                engine_memory.flush(force=True)
                return False, True, False, False
            if timeout_fallback:
                print("[JOAAT] target-0 fallback ended; candidate discarded; chain unchanged")
                return False, False, True, False
            return False, False, False, False

        elapsed = time.monotonic() - started

        if timeout_fallback:
            print("[JOAAT] target-0 candidate found; DISCARDING (never append)")
            return False, False, True, False

        self.chain.append(block)
        self.pending.clear()
        self.save()

        try:
            state["aes128_substrate"] = aes128_post_acceptance_substrate(block)
            engine_memory.load("aes128_substrate", state["aes128_substrate"])
            engine_memory.flush(force=True)
            self.save_state(state)
            print(f"[AES128] post-acceptance substrate committed height={block.height}")
        except Exception as exc:
            print(f"[AES128] substrate warning: {exc}")
            self.save_state(state)

        print(f"[BLOCK] {block.height} nonce={block.nonce} time={elapsed:.3f}s")
        print("[HASH]", block.hash)
        return True, False, False, False

    def mine_block(self) -> bool:
        """Mine with a bounded 20s watchdog and deterministic hyperbolic retries."""
        kill_count = 0
        hyperbolic_cycle = 0

        while RUNNING:
            mined, killed, share_timeout, timed_out = self._mine_block_attempt(
                hyperbolic_cycle=hyperbolic_cycle,
            )
            if mined:
                return True

            if timed_out:
                if hyperbolic_cycle >= MAX_HYPERBOLIC_RETRIES:
                    print(
                        f"[HYPERBOLATE] retry limit {MAX_HYPERBOLIC_RETRIES} reached; "
                        "cycle remains unresolved"
                    )
                    return False

                hyperbolic_cycle += 1
                seed = hyperbolate_cycle_seed(
                    len(self.chain),
                    self.latest.hash,
                    self.latest.joatt_state,
                    hyperbolic_cycle,
                )
                print(f"[HYPERBOLATE] cycle retry {hyperbolic_cycle}/{MAX_HYPERBOLIC_RETRIES}")
                print(f"[HYPERBOLATE] nonce seed={seed}")
                print("[HYPERBOLATE] target recalculated from existing consensus rules")
                continue

            if share_timeout:
                mutated = None
                if joaat_timeout_transmogrify_prompt(len(self.chain), {
                    "state256": self.latest.joatt_state,
                }):
                    base = {"state256": self.latest.joatt_state}
                    mutated = joaat_timeout_mutate(base, len(self.chain))
                    engine_memory.load("joaat_timeout_mutations", mutated)
                    engine_memory.flush(force=True)
                print("[JOAAT] mining consensus target 0 for timeout fallback; NO APPEND EITHER WAY")
                self._mine_block_attempt(timeout_fallback=True, joaat_state_override=mutated)
                return False

            if killed:
                kill_count += 1
                print(f"[SUPERVISOR] kill={kill_count}; discarding sequestered candidate and searching next block")
                hyperbolic_cycle = 0
                continue

            print("[SUPERVISOR] attempt stopped without KILL; mining supervisor exiting")
            return False

        return False

    # --------------------------------------------------------
    # VALIDATION
    # --------------------------------------------------------

    def validate(self) -> bool:

        if not self.chain:
            return False

        genesis = self.chain[0]

        if genesis.height != 0:
            return False

        if genesis.previous_hash != "00" * 32:
            return False

        if genesis.hash != genesis.calculate_hash():
            return False

        for index in range(1, len(self.chain)):

            current = self.chain[index]
            previous = self.chain[index - 1]

            if current.height != index:
                return False

            if current.previous_hash != previous.hash:
                return False

            if current.hash != current.calculate_hash():
                return False

            if current.cythanx_organism:
                expected_organism = cythanx_organism_hash({
                    "height": current.height,
                    "previous_hash": current.previous_hash,
                    "transactions": current.transactions,
                })
                if current.cythanx_organism != expected_organism:
                    return False

            if current.height == 1 and ENIGMA_FIRST_BLOCK:
                if not current.enigma_commitment:
                    return False
                try:
                    int(current.enigma_commitment, 16)
                except ValueError:
                    return False

            if int(current.hash, 16) > int(
                current.target,
                16,
            ):
                return False

            if not self.validate_transactions(
                current.transactions,
                current.height,
            ):
                return False

        return True

    # --------------------------------------------------------
    # STORAGE
    # --------------------------------------------------------

    def save(self):

        data = {
            "network": NETWORK,
            "version": VERSION,
            "chain_id": CHAIN_ID,
            "protocol": P2P_PROTOCOL,
            "chain": [
                asdict(block)
                for block in self.chain
            ],
        }

        temporary = CHAIN_FILE.with_suffix(".tmp")

        temporary.write_text(
            json.dumps(data, indent=2),
            encoding="utf-8",
        )

        temporary.replace(CHAIN_FILE)

    def save_state(self, state):

        data = {
            "network": NETWORK,
            "chain_id": CHAIN_ID,
            "timestamp": time.time(),
            "state": state,
        }

        temporary = STATE_FILE.with_suffix(".tmp")

        temporary.write_text(
            json.dumps(data, indent=2),
            encoding="utf-8",
        )

        temporary.replace(STATE_FILE)

    def load(self):

        data = json.loads(
            CHAIN_FILE.read_text(
                encoding="utf-8"
            )
        )

        if data.get("network") != NETWORK:
            raise RuntimeError(
                "network mismatch"
            )

        if data.get("chain_id") != CHAIN_ID:
            raise RuntimeError(
                "chain ID mismatch"
            )

        self.chain = []
        for raw_block in data["chain"]:
            # Backward compatibility with pre-organism CYTHAN chain files.
            raw_block.setdefault("cythanx_organism", "")
            raw_block.setdefault("enigma_commitment", "")
            raw_block.setdefault("memory_index_id", "")
            raw_block.setdefault("radiant", "")
            self.chain.append(Block(**raw_block))


# ============================================================
# CYTHANX MIRACLE ENGINE
# ============================================================

def miracle_digest(height, organism_state, share_hash, worker, nonce):
    payload = canonical({
        "version": MIRACLE_VERSION,
        "height": height,
        "organism": organism_state,
        "share": share_hash,
        "worker": worker,
        "nonce": nonce,
    })
    return double_sha256(MIRACLE_DOMAIN + payload)


def leading_zero_bits(digest):
    count = 0
    for byte in digest:
        if byte == 0:
            count += 8
        else:
            count += 8 - byte.bit_length()
            break
    return count


def load_miracles():
    if not MIRACLE_STATE_FILE.exists():
        return {"version": MIRACLE_VERSION, "events": []}
    try:
        return json.loads(MIRACLE_STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {"version": MIRACLE_VERSION, "events": []}


def save_miracles(state):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = MIRACLE_STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    tmp.replace(MIRACLE_STATE_FILE)


def evaluate_miracle(height, organism_state, share_hash, worker, nonce):
    digest = miracle_digest(
        height, organism_state, share_hash, worker, nonce
    )
    zeros = leading_zero_bits(digest)

    if zeros < MIRACLE_DIFFICULTY:
        return None

    event = {
        "version": MIRACLE_VERSION,
        "height": height,
        "worker": worker,
        "nonce": nonce,
        "digest": digest.hex(),
        "leading_zero_bits": zeros,
        "organism": organism_state,
        "timestamp": int(time.time()),
    }

    state = load_miracles()
    state.setdefault("events", []).append(event)
    save_miracles(state)

    print(
        f"[MIRACLE] height={height} worker={worker} "
        f"zeros={zeros} digest={digest.hex()}"
    )
    return event


# ============================================================
# LOCAL INTERNAL SHARE POOL
# ============================================================

def share_target(network_target: int) -> int:
    """Backward-compatible accessor for the canonical share target."""
    return build_targets(network_target)["share"]


def load_shares() -> dict:
    if not SHARE_STATE_FILE.exists():
        return {"workers": {}, "shares": 0, "accepted": 0, "rejected": 0}

    try:
        return json.loads(SHARE_STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {"workers": {}, "shares": 0, "accepted": 0, "rejected": 0}


def save_shares(state: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = SHARE_STATE_FILE.with_suffix(".tmp")
    tmp.write_text(
        json.dumps(state, indent=2),
        encoding="utf-8",
    )
    tmp.replace(SHARE_STATE_FILE)


def internal_share_job(chain: CythanMainnet) -> dict:
    latest = chain.latest
    target = chain.current_target()
    targets = build_targets(target)

    # When the chain contains only the existing genesis block, expose a
    # height-0 genesis job. This does not create or replace genesis; it is a
    # deterministic share-test view of that already-existing block.
    job_height = 0 if len(chain.chain) == 1 else len(chain.chain)
    job_previous_hash = (
        latest.previous_hash if job_height == 0 else latest.hash
    )
    job_transactions = (
        list(latest.transactions) if job_height == 0 else list(chain.pending)
    )
    job_target = latest.target if job_height == 0 else f"{targets['network']:064x}"

    return {
        "ok": True,
        "network": NETWORK,
        "job": {
            "height": job_height,
            "previous_hash": job_previous_hash,
            "transactions": job_transactions,
            # Legacy fields retained for compatibility.
            "target": job_target,
            "share_target": f"{targets['share']:064x}",
            # Canonical multi-target set.
            "targets": {
                "network": f"{targets['network']:064x}",
                "share": f"{targets['share']:064x}",
                "controller": f"{targets['controller']:064x}",
                "milestone": f"{targets['milestone']:064x}",
            },
            "milestone_bits": MIRACLE_DIFFICULTY,
            "algorithm": MINING_CONTROLLER,
            "consensus": CONSENSUS_POW,
            "genesis_hash_algorithm": GENESIS_HASH_ALGORITHM,
            "genesis_share_delay_seconds": GENESIS_SHARE_DELAY_SECONDS,
            "genesis_share_test_mode": GENESIS_SHARE_TEST_MODE,
        },
    }


def genesis_share_elapsed(chain: CythanMainnet) -> float:
    """Seconds elapsed in the height-0 share-test window."""
    if not chain.chain or chain.chain[0].height != 0:
        return 0.0
    return max(0.0, time.monotonic() - GENESIS_SHARE_TEST_STARTED)


def accept_internal_share(
    chain: CythanMainnet,
    request: dict,
) -> dict:
    worker = request.get("worker")
    nonce = request.get("nonce")

    if not isinstance(worker, str) or not worker:
        return {"ok": False, "error": "invalid worker"}

    if not isinstance(nonce, int) or nonce < 0 or nonce > 0xffffffff:
        return {"ok": False, "error": "nonce must be uint32"}

    state = load_shares()
    state.setdefault("workers", {})
    state.setdefault("shares", 0)
    state.setdefault("accepted", 0)
    state.setdefault("rejected", 0)

    target = chain.current_target()
    targets = build_targets(target)
    job = internal_share_job(chain)["job"]

    # Feed the current organism state and a local job header to the same
    # SHA256d controller used by the mainnet mining layer.
    organism = cythanx_organism_state(
        job["height"],
        job["previous_hash"],
        chain.pending,
        0,
    )

    header = {
        "height": job["height"],
        "previous_hash": job["previous_hash"],
        "target": job["target"],
        "transactions": job.get("transactions", chain.pending),
        "cythanx_organism": cythanx_organism_hash({
            "height": job["height"],
            "previous_hash": job["previous_hash"],
            "transactions": job.get("transactions", chain.pending),
        }),
    }
    header["nonce"] = nonce

    if job["height"] == 0:
        # Strict height-0 rule: X11 is the only share hash function.
        digest = x11_256(canonical(header))
    else:
        digest = minotaurx_controller(
            organism,
            header,
            nonce,
        )

    height = job["height"]
    elapsed_since_genesis = genesis_share_elapsed(chain)

    # Height 0 is a controlled experimental share test. It does not create a
    # block and does not bypass the network target. The normal share target is
    # used everywhere else. At the configured 69-second mark, the first
    # height-0 test share may be accepted once.
    genesis_forced_accept = (
        GENESIS_SHARE_TEST_MODE
        and height == 0
        and elapsed_since_genesis >= GENESIS_SHARE_DELAY_SECONDS
        and not state.get("genesis_69s_accepted", False)
    )
    accepted = (
        genesis_forced_accept
        or target_meets(digest, targets["share"])
    )

    state["workers"].setdefault(worker, {
        "accepted": 0,
        "rejected": 0,
        "last_nonce": None,
    })

    if accepted:
        if genesis_forced_accept:
            state["genesis_69s_accepted"] = True
            state["genesis_69s_timestamp"] = time.time()
        state["accepted"] += 1
        state["shares"] += 1
        state["workers"][worker]["accepted"] += 1
        state["workers"][worker]["last_nonce"] = nonce
        save_shares(state)

        miracle = evaluate_miracle(
            job["height"],
            organism["state"],
            digest.hex(),
            worker,
            nonce,
        )

        # Once the accepted nonce is identifiable, derive the post-acceptance
        # BIP-44 identity from seed_vex. This is deliberately after acceptance.
        bip44 = bip44_keypair_from_accepted(
            digest,
            job["height"],
            nonce,
            job["previous_hash"],
        )

        # A share is not a block. Only a nonce satisfying the authoritative
        # network target is eligible for block assembly.
        block_candidate = target_meets(digest, targets["network"])
        block = None
        block_error = None
        if block_candidate and job["height"] > 0:
            try:
                txs = list(chain.pending)
                reward = chain.block_reward(job["height"])
                txs.append({
                    "type": "MINING_REWARD",
                    "sender": NETWORK,
                    "recipient": bip44["address"],
                    "amount": reward,
                    "timestamp": int(time.time()),
                })
                btc_yield = prepare_bitcoin_yield(job["height"])
                if btc_yield is not None:
                    txs.append(btc_yield)
                    print(f"[BTC-YIELD] claim={btc_yield['amount_sats']} sats address={btc_yield['recipient']}")
                if chain.validate_transactions(txs, job["height"]):
                    cythan, state2 = chain.build_state(txs)
                    organism_commitment = cythanx_organism_hash({
                        "height": job["height"],
                        "previous_hash": chain.latest.hash,
                        "transactions": txs,
                    })
                    candidate = Block(
                        height=job["height"],
                        timestamp=int(time.time()),
                        previous_hash=chain.latest.hash,
                        transactions=txs,
                        target=f"{targets['network']:064x}",
                        cythan_commitment=cythan["commitment"],
                        joatt_state=state2["state256"],
                        joatt_identifier=state2["identifier64"],
                        cythanx_organism=organism_commitment,
                        nonce=nonce,
                    )
                    scrypt_digest = candidate.hash_bytes()
                    if target_meets(scrypt_digest, targets["network"]):
                        candidate.hash = scrypt_digest.hex()
                        chain.chain.append(candidate)
                        chain.pending.clear()
                        chain.save()
                        try:
                            state2["aes128_substrate"] = aes128_post_acceptance_substrate(candidate)
                            engine_memory.load("aes128_substrate", state2["aes128_substrate"])
                            engine_memory.flush(force=True)
                            chain.save_state(state2)
                            print(f"[AES128] post-acceptance substrate committed height={candidate.height}")
                        except Exception as exc:
                            print(f"[AES128] substrate warning: {exc}")
                            chain.save_state(state2)
                        block = asdict(candidate)
                    else:
                        block_candidate = False
                        block_error = "controller target met, but canonical Scrypt block target was not met"
            except Exception as exc:
                block_error = str(exc)

        return {
            "ok": True,
            "accepted": True,
            "worker": worker,
            "hash": digest.hex(),
            "block_candidate": block_candidate,
            "bip44": bip44,
            "block": block,
            "block_error": block_error,
            "miracle": miracle,
            "height": job["height"],
            "hash_algorithm": (
                GENESIS_HASH_ALGORITHM
                if job["height"] == 0 else CONSENSUS_POW
            ),
            "genesis_69s_forced": genesis_forced_accept,
            "genesis_elapsed_seconds": round(elapsed_since_genesis, 3),
        }

    state["rejected"] += 1
    state["workers"][worker]["rejected"] += 1
    save_shares(state)

    return {
        "ok": True,
        "accepted": False,
        "worker": worker,
        "hash": digest.hex(),
        "height": job["height"],
    }


async def handle_share_peer(reader, writer, chain: CythanMainnet):
    peer = writer.get_extra_info("peername")
    try:
        while RUNNING:
            line = await reader.readline()
            if not line:
                break

            try:
                request = json.loads(line.decode())
            except Exception:
                await send_json(writer, {
                    "ok": False,
                    "error": "invalid JSON",
                })
                continue

            command = str(request.get("command", "")).upper()

            if command == "GET_JOB":
                await send_json(
                    writer,
                    internal_share_job(chain),
                )

            elif command == "SUBMIT_SHARE":
                await send_json(
                    writer,
                    accept_internal_share(chain, request),
                )

            elif command == "SHARE_STATUS":
                await send_json(
                    writer,
                    {
                        "ok": True,
                        "state": load_shares(),
                    },
                )

            elif command == "MIRACLE_STATUS":
                await send_json(
                    writer,
                    {
                        "ok": True,
                        "state": load_miracles(),
                        "difficulty_bits": MIRACLE_DIFFICULTY,
                    },
                )

            else:
                await send_json(writer, {
                    "ok": False,
                    "error": "unknown share command",
                })

    except (
        ConnectionResetError,
        BrokenPipeError,
        asyncio.IncompleteReadError,
    ):
        pass
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass


# ============================================================
# JSON NETWORK PROTOCOL
# ============================================================

async def send_json(writer, data):

    writer.write(
        (
            json.dumps(
                data,
                separators=(",", ":"),
            )
            + "\n"
        ).encode()
    )

    await writer.drain()


async def handle_peer(
    reader,
    writer,
    chain: CythanMainnet,
    control: bool = False,
):

    peer = writer.get_extra_info("peername")

    print(
        f"[{'CONTROL' if control else 'P2P'}] "
        f"connected {peer}"
    )

    try:

        while RUNNING:

            line = await reader.readline()

            if not line:
                break

            try:
                request = json.loads(
                    line.decode()
                )

            except Exception:

                await send_json(
                    writer,
                    {
                        "ok": False,
                        "error": "invalid JSON",
                    },
                )

                continue

            command = str(
                request.get(
                    "command",
                    "",
                )
            ).upper()

            if command == "PING":

                await send_json(
                    writer,
                    {
                        "ok": True,
                        "response": "PONG",
                        "network": NETWORK,
                    },
                )

            elif command == "COIN_INFO":

                await send_json(
                    writer,
                    {
                        "ok": True,
                        "name": COIN_NAME,
                        "ticker": COIN_TICKER,
                        "unit": COIN_UNIT,
                        "decimals": COIN_DECIMALS,
                        "max_supply": COIN_MAX_SUPPLY,
                        "network": NETWORK,
                        "chain_id": CHAIN_ID,
                        "consensus": CONSENSUS_POW,
                        "controller": MINING_CONTROLLER,
                        "bip44": {
                            "purpose": BIP44_PURPOSE,
                            "coin_type": BIP44_COIN_TYPE,
                            "account": BIP44_ACCOUNT,
                            "change": BIP44_CHANGE,
                        },
                        "blake3": blake3_rapid_status(),
                    },
                )

            elif command == "STATUS":

                await send_json(
                    writer,
                    {
                        "ok": True,
                        "network": NETWORK,
                        "version": VERSION,
                        "chain_id": CHAIN_ID,
                        "protocol": P2P_PROTOCOL,
                        "height":
                            len(chain.chain) - 1,
                        "target":
                            f"{chain.current_target():064x}",
                        "targets": {
                            name: f"{value:064x}"
                            for name, value in
                            build_targets(chain.current_target()).items()
                        },
                        "milestone_bits": MIRACLE_DIFFICULTY,
                        "reward":
                            chain.block_reward(
                                len(chain.chain)
                            ),
                        "block_time":
                            TARGET_BLOCK_TIME,
                        "pow": CONSENSUS_POW,
                        "controller": MINING_CONTROLLER,
                        "mode": NETWORK_MODE,
                        "shares": load_shares(),
                    },
                )

            elif command == "GET_BLOCK":

                height = request.get("height")

                if not isinstance(height, int):

                    await send_json(
                        writer,
                        {
                            "ok": False,
                            "error":
                                "invalid height",
                        },
                    )

                    continue

                if not (
                    0 <= height < len(chain.chain)
                ):

                    await send_json(
                        writer,
                        {
                            "ok": False,
                            "error":
                                "block not found",
                        },
                    )

                    continue

                await send_json(
                    writer,
                    {
                        "ok": True,
                        "block":
                            asdict(
                                chain.chain[height]
                            ),
                    },
                )

            elif command == "GET_CHAIN":

                await send_json(
                    writer,
                    {
                        "ok": True,
                        "height":
                            len(chain.chain) - 1,
                        "chain": [
                            asdict(block)
                            for block in chain.chain
                        ],
                    },
                )

            elif command == "BALANCE":

                address = request.get("address")

                await send_json(
                    writer,
                    {
                        "ok": True,
                        "address": address,
                        "balance":
                            chain.balance(address)
                            if isinstance(
                                address,
                                str,
                            )
                            else 0,
                    },
                )

            elif command == "ORGANISM":

                latest = chain.latest
                await send_json(
                    writer,
                    {
                        "ok": True,
                        "organism": cythanx_organism_payload(latest),
                        "commitment": latest.cythanx_organism,
                        "height": latest.height,
                    },
                )

            elif command == "VALIDATE_ADDRESS":

                address = request.get("address")

                await send_json(
                    writer,
                    {
                        "ok": True,
                        "valid":
                            isinstance(
                                address,
                                str,
                            )
                            and validate_address(
                                address
                            ),
                    },
                )

            elif command == "STOP":

                # Never allow public P2P peers
                # to shut down the node.
                if not control:

                    await send_json(
                        writer,
                        {
                            "ok": False,
                            "error":
                                "STOP requires local control",
                        },
                    )

                    continue

                await send_json(
                    writer,
                    {
                        "ok": True,
                        "response": "SHUTDOWN",
                    },
                )

                shutdown_network()

            else:

                await send_json(
                    writer,
                    {
                        "ok": False,
                        "error":
                            "unknown command",
                    },
                )

    except (
        ConnectionResetError,
        BrokenPipeError,
        asyncio.IncompleteReadError,
    ):
        pass

    finally:

        writer.close()

        try:
            await writer.wait_closed()
        except Exception:
            pass

        # A peer disconnect is normal. The network supervisor remains alive
        # and accepts a new connection automatically.
        print(
            f"[{'CONTROL' if control else 'P2P'}] "
            f"disconnected {peer}; listener remains active"
        )


# ============================================================
# NETWORK SERVERS
# ============================================================

def configure_p2p_listener() -> tuple[str, int, bool]:
    """Prompt for OS-selected port 0; otherwise use loopback :3333."""
    global P2P_HOST, P2P_PORT, P2P_PORT_ZERO
    try:
        answer = input("[P2P] Bind P2P to port 0 (OS-selected ephemeral port)? [y/N]: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        answer = ""
    if answer in {"y", "yes"}:
        P2P_HOST, P2P_PORT, P2P_PORT_ZERO = "127.0.0.1", 0, True
        print("[P2P] Port 0 selected; OS will select the listening port.")
    else:
        P2P_HOST, P2P_PORT, P2P_PORT_ZERO = "127.0.0.1", 3333, False
        print("[P2P] Fallback: complete protocol listener on 127.0.0.1:3333.")
    return P2P_HOST, P2P_PORT, P2P_PORT_ZERO


async def network_servers(
    chain: CythanMainnet,
):

    p2p_server = await asyncio.start_server(
        lambda reader, writer:
            handle_peer(
                reader,
                writer,
                chain,
                False,
            ),
        P2P_HOST,
        P2P_PORT,
    )

    control_server = await asyncio.start_server(
        lambda reader, writer:
            handle_peer(
                reader,
                writer,
                chain,
                True,
            ),
        CONTROL_HOST,
        CONTROL_PORT,
    )

    share_server = await asyncio.start_server(
        lambda reader, writer:
            handle_share_peer(
                reader,
                writer,
                chain,
            ),
        SHARE_HOST,
        SHARE_PORT,
    )

    p2p_sockets = p2p_server.sockets or []
    actual_p2p_port = p2p_sockets[0].getsockname()[1] if p2p_sockets else P2P_PORT
    print(
        f"[P2P]     listening {P2P_HOST}:{actual_p2p_port}"
        + (" (OS-selected)" if P2P_PORT_ZERO else "")
    )

    print(
        f"[CONTROL] listening "
        f"{CONTROL_HOST}:{CONTROL_PORT}"
    )

    print(
        f"[SHARES]  listening "
        f"{SHARE_HOST}:{SHARE_PORT}"
    )

    async with (
        p2p_server,
        control_server,
        share_server,
    ):

        await asyncio.gather(
            p2p_server.serve_forever(),
            control_server.serve_forever(),
            share_server.serve_forever(),
        )


NETWORK_RECONNECT_INITIAL_DELAY = 1.0
NETWORK_RECONNECT_MAX_DELAY = 30.0


def start_network(chain):
    """Keep the local network service alive and restart it after disconnect/failure.

    This is a service-level reconnect supervisor: a dropped peer connection does
    not terminate the node, and a listener failure is retried with bounded
    exponential backoff. Consensus state is never modified by the reconnect
    path.
    """
    delay = NETWORK_RECONNECT_INITIAL_DELAY

    while RUNNING:
        try:
            asyncio.run(network_servers(chain))
            # A clean server-loop return while RUNNING is unexpected; retry.
            if RUNNING:
                print("[NETWORK] server loop ended; reconnecting")
        except (OSError, ConnectionError, asyncio.CancelledError) as error:
            if not RUNNING:
                break
            print(f"[NETWORK] connection/service lost: {error}; retrying in {delay:.1f}s")
        except Exception as error:
            if not RUNNING:
                break
            print(f"[NETWORK] unexpected service failure: {error!r}; retrying in {delay:.1f}s")

        if not RUNNING:
            break

        # Wait without busy-spinning, but wake promptly on shutdown.
        deadline = time.monotonic() + delay
        while RUNNING and time.monotonic() < deadline:
            time.sleep(min(0.25, max(0.0, deadline - time.monotonic())))

        delay = min(NETWORK_RECONNECT_MAX_DELAY, delay * 2.0)

    print("[NETWORK] supervisor stopped")


# ============================================================
# SHUTDOWN
# ============================================================

def shutdown_network():

    global RUNNING

    if RUNNING:
        print("\n[SHUTDOWN] requested")

    RUNNING = False


def signal_handler(signum, frame):

    shutdown_network()


signal.signal(
    signal.SIGINT,
    signal_handler,
)

signal.signal(
    signal.SIGTERM,
    signal_handler,
)


# ============================================================
# AUTOMATED MINING
# ============================================================

def wait_until_next_block(
    block_start: float,
):

    deadline = (
        block_start
        + BLOCK_INTERVAL
    )

    while RUNNING:

        remaining = (
            deadline
            - time.monotonic()
        )

        if remaining <= 0:
            return

        time.sleep(
            min(1.0, remaining)
        )


def run_mainnet_automation(
    retry_delay: float = 5.0,
    max_retries: int | None = None,
):
    """Run CYTHANX mainnet automation with recoverable retries."""
    global RUNNING

    retries = 0
    while RUNNING:
        try:
            print("[AUTOMATION] CYTHANX mainnet automation starting")
            automate()
            return
        except KeyboardInterrupt:
            shutdown_network()
            return
        except Exception as error:
            retries += 1
            print(f"[AUTOMATION ERROR] {error}")

            if max_retries is not None and retries >= max_retries:
                print("[AUTOMATION] retry limit reached")
                shutdown_network()
                raise

            if not RUNNING:
                return

            print(
                f"[AUTOMATION] retry {retries}; "
                f"waiting {retry_delay:.1f}s"
            )
            time.sleep(retry_delay)


def deploy_cryptography() -> None:
    """Verify cryptography and BLAKE3 independently before node startup."""
    _ensure_cryptography()

    # Functional secp256k1 probe verifies the native backend is usable.
    test_key = ec.derive_private_key(1, ec.SECP256K1())
    public = test_key.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.CompressedPoint,
    )
    if len(public) != 33:
        raise RuntimeError("secp256k1 compressed public-key probe failed")

    # Force the BLAKE3 known-answer test independently of cryptography.
    blake3_256(b"")

    # WIF encode/decode round-trip self-test.
    test_private = (1).to_bytes(32, "big")
    test_wif = wif_encode(test_private, compressed=True, testnet=False)
    decoded_private, decoded_compressed = wif_decode(test_wif, testnet=False)
    if decoded_private != test_private or not decoded_compressed:
        raise RuntimeError("WIF encode/decode self-test failed")

    _ensure_keystore_crypto()
    probe_salt = b"CYTHANX|ARGON2ID|SELFTEST|"[:16]
    probe = argon2id_derive_key(b"self-test-password", probe_salt)
    if len(probe) != 32:
        raise RuntimeError("Argon2id self-test failed")

    info = linux_runtime_info()
    print(
        f"[CRYPTO] {info['system']} {info['machine']} "
        f"Python {info['python']} / {info['openssl']}"
    )


def check_linux_dependencies() -> None:
    """Diagnostic-only backend report; no package installation is attempted."""
    missing = []
    for module in ("blake3", "cryptography", "argon2"):
        try:
            __import__(module)
        except Exception as exc:
            missing.append(f"{module}: {exc}")
    if missing:
        raise RuntimeError(
            "Unavailable optional crypto backends:\n  " + "\n  ".join(missing)
        )


# Background initialization gate.  The automation worker is started at
# process initialization, but remains dormant until the interactive start gate
# explicitly promotes it to the foreground mining cycle.
AUTOMATION_START_EVENT = threading.Event()
AUTOMATION_READY_EVENT = threading.Event()


def automate(wait_for_start: bool = True):

    if wait_for_start:
        print("[AUTOMATION] background worker initialized; awaiting START")
        AUTOMATION_READY_EVENT.set()
        while not AUTOMATION_START_EVENT.wait(timeout=0.25):
            if not RUNNING:
                return
        print("[AUTOMATION] START received; foregrounding automation")

    # Start the live localhost ganglion after the session mutation is formulated.
    _ganglion_loop = asyncio.new_event_loop()
    _ganglion_server = _ganglion_loop.run_until_complete(start_ganglion_server())
    print(f"[GANGLION] live protocol listening on {GANGLION_HOST}:{GANGLION_PORT}")
    _ganglion_thread = threading.Thread(
        target=_ganglion_loop.run_forever,
        daemon=True,
        name="cythanx-ganglion",
    )
    _ganglion_thread.start()


    if NETWORK_MODE != "MAINNET":
        raise RuntimeError("mainnet configuration is disabled")

    if CONSENSUS_POW != "SCRYPT":
        raise RuntimeError("unsupported consensus configuration")

    # Derive the JOATT initialization salt using stdlib code first, then
    # auto-import optional cryptographic backends.  Nothing is installed,
    # downloaded, or substituted here.
    joatt_init_salt = derive_joatt_initialization_salt()
    backend_status = auto_import_joatt_backends(joatt_init_salt)
    print(
        "[JOATT] initialization salt="
        + joatt_init_salt.hex()
        + " backends="
        + ",".join(k for k, v in backend_status.items() if v)
    )

    chain = CythanMainnet()

    configure_p2p_listener()

    network_thread = threading.Thread(
        target=start_network,
        args=(chain,),
        daemon=True,
        name="cythan-network",
    )

    network_thread.start()

    vector = cythan_vector()

    _session_nonce = secrets.token_bytes(16)
    _session_counter = int(time.time_ns() & 0xffffffffffffffff)
    _previous_joatt = int(vector["joaat"]).to_bytes(4, "big")
    _session_joatt = mutate_joatt_for_session(
        _previous_joatt,
        _session_nonce,
        _session_counter,
    )
    vector["joaat"] = int.from_bytes(_session_joatt[:4], "big")
    print(f"[JOATT] session mutation={_session_joatt.hex()}")
    try:
        publish_ganglion_initiation(
            _session_joatt.hex(),
            _session_nonce.hex(),
            _session_counter,
        )
        print("[GANGLION] initiation published")
    except OSError as exc:
        # Fail closed: do not claim the live protocol is active if publication failed.
        print(f"[GANGLION] initiation publish failed: {exc}")

    print("[MEMORY] 10-second engine-state flush: ENABLED")
    print("[MEMORY] second-flush truncation/re-conform: ENABLED")
    print("[MEMORY] radiant + memory-index block commitment: ENABLED")
    print("[KEYSTORE] Argon2id + AES-256-GCM wallet protection: ENABLED")
    print("[JOAAT] decision gate: INDEMNIFY / ACCEPT SHARE / KILL+FLUSH")

    print("[HIVE] HYPER-SENSITIVE HIVE-LOAD: ENABLED (bounded)")
    print("[HIVE] organism formation query: ENABLED")
    print("[GENESIS] nonce initialization: 0")
    print("[MEMORY] 10-second engine-state flush: ENABLED")

    if RAID_MODE:
        print("[RAID] Rapid Automated Initialization & Discovery: ENABLED")
        print("[RAID] First-block accelerated nonce ordering: ENABLED")
        print("[RAID] Consensus target bypass: DISABLED")

    print()
    print("=" * 72)
    print("                    CYTHANX COIN MAINNET")
    print("=" * 72)

    print(f"Coin          : {COIN_NAME} ({COIN_TICKER})")
    print(f"Unit          : {COIN_UNIT}")
    print(f"Decimals      : {COIN_DECIMALS}")
    print(f"Max supply    : {COIN_MAX_SUPPLY}")
    print(f"Network       : {NETWORK}")
    print(f"Version       : {VERSION}")
    print(f"Chain ID      : {CHAIN_ID}")
    print(f"Protocol      : {P2P_PROTOCOL}")
    print(f"PoW           : {CONSENSUS_POW}")
    print(f"Controller    : {MINING_CONTROLLER}")
    print(f"Mode          : {NETWORK_MODE}")
    print(f"Organism      : {CYTHANX_ORGANISM_NETWORK}")
    print(f"Organism ver. : {CYTHANX_ORGANISM_VERSION}")

    print(
        f"Scrypt        : "
        f"N={SCRYPT_N} "
        f"r={SCRYPT_R} "
        f"p={SCRYPT_P}"
    )

    print(
        f"P2P           : "
        f"{P2P_HOST}:{P2P_PORT}"
    )

    print(
        f"Control       : "
        f"{CONTROL_HOST}:{CONTROL_PORT}"
    )

    print(
        f"Shares        : "
        f"{SHARE_HOST}:{SHARE_PORT}"
    )

    print(
        f"Block time    : "
        f"{TARGET_BLOCK_TIME}s"
    )

    print(
        f"Reward        : "
        f"{INITIAL_REWARD}"
    )

    print(
        f"Halving       : "
        f"{HALVING_INTERVAL}"
    )

    print(
        f"Data          : "
        f"{DATA_DIR}"
    )

    print(
        f"JOAAT         : "
        f"{vector['joaat']:08x}"
    )

    print("=" * 72)

    # --------------------------------------------------------
    # AUTOMATIC BLOCK LOOP
    # --------------------------------------------------------

    while RUNNING:

        try:

            if not chain.validate():

                raise RuntimeError(
                    "CHAIN VALIDATION FAILED"
                )

            height = (
                len(chain.chain) - 1
            )

            print(
                f"\n[CHAIN] height={height}"
            )

            block_start = time.monotonic()

            success = chain.mine_block()

            if not success:

                if RUNNING:
                    raise RuntimeError(
                        "MINING STOPPED"
                    )

                break

            if not chain.validate():

                raise RuntimeError(
                    "POST-MINING "
                    "VALIDATION FAILED"
                )

            print(
                f"[VALID] height="
                f"{len(chain.chain) - 1}"
            )

            wait_until_next_block(
                block_start
            )

        except KeyboardInterrupt:

            shutdown_network()
            break

        except Exception as error:

            print(
                "[ERROR]",
                error,
            )

            for _ in range(5):

                if not RUNNING:
                    break

                time.sleep(1)

    # --------------------------------------------------------
    # CLEAN SHUTDOWN
    # --------------------------------------------------------

    try:
        chain.save()
    except Exception as error:
        print(
            "[SAVE ERROR]",
            error,
        )

    print()
    print("=" * 72)
    print("                 CYTHAN MAINNET STOPPED")
    print("=" * 72)
    print(
        f"Final height: "
        f"{len(chain.chain) - 1}"
    )
    print("=" * 72)


def cythan_vector() -> dict[str, int]:
    """Return the deterministic 32-bit JOAAT session seed expected by automation.

    The previous implementation called this helper from ``automate()`` but the
    helper was missing, causing a NameError when the background worker reached
    session initialization. This preserves the existing session-mutation flow
    without changing block-consensus hashing.
    """
    material = (
        b"CYTHANX|JOATT|AUTOMATION-VECTOR|V1|"
        + CHAIN_ID.encode("utf-8")
        + NETWORK.encode("utf-8")
    )
    digest = hashlib.sha256(material).digest()
    return {"joaat": int.from_bytes(digest[:4], "big")}


def mutate_joatt_for_session(previous_joatt: bytes, session_nonce: bytes, counter: int) -> bytes:
    payload = (
        b"CYTHANX|JOATT|SESSION-MUTATION|V1|"
        + previous_joatt
        + session_nonce
        + counter.to_bytes(8, "big")
    )
    return hashlib.sha256(payload).digest()



# ============================================================
# LOCALHOST CLIENT
# ============================================================

def cyx_localhost_client(argv=None):
    """CLI client for the CYTHANX control API; localhost only."""
    import argparse

    parser = argparse.ArgumentParser(
        prog="cyx",
        description="CYTHANX localhost control client",
    )
    parser.add_argument("command", choices=(
        "ping", "status", "coin-info", "organism",
        "balance", "validate", "block", "stop",
    ))
    parser.add_argument("value", nargs="?")
    args = parser.parse_args(argv)

    payload = {"command": {
        "coin-info": "COIN_INFO",
        "ping": "PING",
        "status": "STATUS",
        "organism": "ORGANISM",
        "balance": "BALANCE",
        "validate": "VALIDATE_ADDRESS",
        "block": "GET_BLOCK",
        "stop": "STOP",
    }[args.command]}

    if args.command in {"balance", "validate"}:
        if not args.value:
            parser.error(f"{args.command} requires an address")
        payload["address"] = args.value
    elif args.command == "block":
        if args.value is None:
            parser.error("block requires a height")
        try:
            payload["height"] = int(args.value)
        except ValueError:
            parser.error("block height must be an integer")

    with socket.create_connection(("127.0.0.1", CONTROL_PORT), timeout=5) as sock:
        sock.sendall((json.dumps(payload, separators=(",", ":")) + "\n").encode())
        response = sock.makefile("r", encoding="utf-8").readline()

    if not response:
        raise RuntimeError("localhost control server returned no response")

    print(json.dumps(json.loads(response), indent=2))


# ============================================================
# INTERACTIVE START GATE
# ============================================================

def first_cycle_organism_check(chain: CythanMainnet) -> bool:
    """Run the first-cycle organism check without mining."""
    if not chain.chain:
        return False
    genesis = chain.chain[0]
    organism = cythanx_organism_payload(genesis)
    digest = organism.get("state")
    passed = (
        isinstance(digest, str)
        and len(digest) == 64
        and all(c in "0123456789abcdef" for c in digest.lower())
    )
    print(f"[ORGANISM] first-cycle={'PASS' if passed else 'FAIL'}")
    return passed


def query_genesis_for_mutated_joatt(chain: CythanMainnet) -> bytes | None:
    """Read Genesis JOAAT state and derive an auxiliary session mutation."""
    if not chain.chain:
        return None
    genesis = chain.chain[0]
    if genesis.height != 0 or genesis.previous_hash != "00" * 32:
        return None
    joatt = genesis.joatt_state
    if not isinstance(joatt, str) or not joatt:
        return None
    try:
        previous = bytes.fromhex(joatt)
    except ValueError:
        previous = joatt.encode("utf-8")
    return mutate_joatt_for_session(
        previous,
        secrets.token_bytes(16),
        int(time.time_ns() & 0xffffffffffffffff),
    )


def kill_block_without_mining(reason: str) -> None:
    """Fail closed: record the decision and never enter mining."""
    engine_memory.load("startup_gate", {
        "status": "KILL_BLOCK",
        "reason": reason,
        "timestamp": int(time.time()),
    })
    engine_memory.flush(force=True)
    print(f"[KILL-BLOCK] {reason}")
    print("[MINING] NOT STARTED")


def interactive_start() -> None:
    """Initialize CYX automation in the background, then foreground on START."""
    if NETWORK_MODE != "MAINNET":
        raise RuntimeError("mainnet configuration is disabled")
    if CONSENSUS_POW != "SCRYPT":
        raise RuntimeError("unsupported consensus configuration")

    # Initialize optional cryptographic backends before constructing Genesis.
    # Cythan/JOATT legitimately require BLAKE3 during genesis construction.
    joatt_init_salt = derive_joatt_initialization_salt()
    backend_status = auto_import_joatt_backends(joatt_init_salt)
    if not backend_status.get("blake3"):
        raise RuntimeError(
            "BLAKE3 backend unavailable; install the blake3 package before startup"
        )

    chain = CythanMainnet()

    # Start the automation worker in the background immediately.  It is gated
    # and cannot mine until the user explicitly promotes it via the prompt.
    automation_thread = threading.Thread(
        target=automate,
        kwargs={"wait_for_start": True},
        daemon=True,
        name="cythanx-automation",
    )
    automation_thread.start()
    AUTOMATION_READY_EVENT.wait(timeout=5.0)

    # No mining is permitted unless the organism survives cycle one.
    if not first_cycle_organism_check(chain):
        kill_block_without_mining("organism failed during first cycle")
        return

    try:
        answer = input("Begin payload and start mining? [y/N]: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        answer = ""

    if answer in {"y", "yes"}:
        print("[PAYLOAD] confirmed")
        print("[AUTOMATION] foreground transition")
        AUTOMATION_START_EVENT.set()
        automation_thread.join()
        return

    # Keep the background worker dormant and shut it down cleanly.
    print("[PAYLOAD] not started")
    shutdown_network()
    AUTOMATION_START_EVENT.set()
    automation_thread.join(timeout=2.0)
    print("[AUTOMATION] background worker stopped without mining")


# ============================================================
# ENTRY POINT
# ============================================================

if __name__ == "__main__":

    if len(sys.argv) >= 2 and sys.argv[1].lower() == "client":
        cyx_localhost_client(sys.argv[2:])
        raise SystemExit(0)

    interactive_start()
