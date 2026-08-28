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

# BLAKE3 and cryptography are independent backends. Keep their
# initialization separate so a broken secp256k1 backend cannot corrupt
# BLAKE3 state (and vice versa).
try:
    from blake3 import blake3 as _blake3_impl
except Exception as exc:
    raise RuntimeError(
        "BLAKE3 backend failed to import. Install with:\n"
        "  python3 -m pip install --upgrade blake3\n"
        f"Original error: {exc}"
    ) from exc

try:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    _CRYPTOGRAPHY_ERROR = None
    _CRYPTOGRAPHY_READY = True
except Exception as exc:
    _CRYPTOGRAPHY_READY = False
    _CRYPTOGRAPHY_ERROR = exc
    serialization = None
    ec = None

try:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
except Exception:
    AESGCM = None

try:
    from argon2.low_level import hash_secret_raw, Type as Argon2Type
    _ARGON2_READY = True
except Exception:
    hash_secret_raw = None
    Argon2Type = None
    _ARGON2_READY = False


def _ensure_cryptography() -> None:
    """Require the cryptography/secp256k1 backend only where needed."""
    if not _CRYPTOGRAPHY_READY:
        raise RuntimeError(
            "cryptography backend is unavailable. Install/update with: "
            "python3 -m pip install --upgrade cryptography"
        ) from _CRYPTOGRAPHY_ERROR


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
GENESIS_HASH_ALGORITHM = "X11"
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
    return clamp_target(int(network_target) * divisor)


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
    """Return True when a 256-bit digest satisfies a target."""
    return int.from_bytes(digest, "big") <= clamp_target(target)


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
    """Return the reference X11 PoW digest for a byte string.

    X11 is intentionally dependency-backed here rather than approximated by
    a chain of generic hashlib algorithms. The x11_hash package must be
    installed when height-0 X11 processing is enabled.
    """
    try:
        import x11_hash
    except ImportError as exc:
        raise RuntimeError(
            "height-0 X11 requires the 'x11_hash' package; "
            "install with: pip install x11_hash"
        ) from exc

    digest = x11_hash.getPoWHash(data)
    if not isinstance(digest, (bytes, bytearray)) or len(digest) != 32:
        raise ValueError("x11_hash returned an invalid 256-bit digest")
    return bytes(digest)


def scrypt256(
    data: bytes,
    salt: bytes | None = None,
) -> bytes:

    if salt is None:
        salt = data

    return hashlib.scrypt(
        password=data,
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=SCRYPT_DKLEN,
    )


def pbkdf2_sha512(
    data: bytes,
    salt: bytes,
) -> bytes:

    return hashlib.pbkdf2_hmac(
        "sha512",
        data,
        salt,
        2048,
        64,
    )


# ============================================================
# JOAAT
# ============================================================

def joaat(data: bytes) -> int:

    h = 0

    for byte in data:

        h = (h + byte) & 0xffffffff

        h = (
            h +
            ((h << 10) & 0xffffffff)
        ) & 0xffffffff

        h ^= h >> 6

    h = (
        h +
        ((h << 3) & 0xffffffff)
    ) & 0xffffffff

    h ^= h >> 11

    h = (
        h +
        ((h << 15) & 0xffffffff)
    ) & 0xffffffff

    return h & 0xffffffff



# ============================================================
# CYTHANX ORGANISM LAYER
# ============================================================

CYTHANX_ORGANISM_VERSION = "1.0"
CYTHANX_ORGANISM_NETWORK = "CYTHANX-ORGANISM"

# SHA256d/MinotaurX controller:
# The organism digest is fed into a deterministic controller input.
# This does NOT replace CYTHAN's Scrypt consensus by itself.
MINOTAURX_CONTROLLER_VERSION = "1.0"
MINOTAURX_DOMAIN = b"MINOTAURX|CYTHANX|SHA256D|V1|"




def cythanx_organism_hash(data: dict) -> str:
    """
    CYTHANX organism digest derived from the uploaded cythanx6.py
    hash_data construction: canonical JSON -> SHA-256.
    """
    return hashlib.sha256(
        json.dumps(data, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def cythanx_organism_state(
    height: int,
    previous_hash: str,
    transactions: list,
    nonce: int,
) -> dict:
    """
    Build a deterministic organism state for a CYTHAN block.
    This is an auxiliary commitment/state layer; CYTHAN consensus
    remains Scrypt.
    """
    seed = {
        "organism": CYTHANX_ORGANISM_NETWORK,
        "version": CYTHANX_ORGANISM_VERSION,
        "height": height,
        "previous_hash": previous_hash,
        "transactions": transactions,
        "nonce": nonce,
    }

    digest = cythanx_organism_hash(seed)

    return {
        "network": CYTHANX_ORGANISM_NETWORK,
        "version": CYTHANX_ORGANISM_VERSION,
        "seed": digest,
        "state": cythanx_organism_hash({
            "seed": digest,
            "height": height,
            "previous_hash": previous_hash,
        }),
    }


def cythanx_organism_payload(block) -> dict:
    """Return the organism representation attached to a CYTHAN block."""
    return cythanx_organism_state(
        block.height,
        block.previous_hash,
        block.transactions,
        block.nonce,
    )

# ============================================================
# SHA256d / MINOTAURX MINING CONTROLLER
# ============================================================

def minotaurx_controller(
    organism: dict,
    block_header: dict,
    nonce: int,
) -> bytes:
    """
    Feed the CYTHANX organism state into a SHA256d mining-controller
    candidate.

    MinotaurX here is a CYTHAN-local controller name, not a claim that
    this implements an external standardized mining algorithm.
    """
    controller_input = canonical({
        "controller": "MINOTAURX",
        "version": MINOTAURX_CONTROLLER_VERSION,
        "organism": organism,
        "header": block_header,
        "nonce": nonce,
    })

    return double_sha256(
        MINOTAURX_DOMAIN + controller_input
    )


def minotaurx_meets_target(
    organism: dict,
    block_header: dict,
    nonce: int,
    target: int,
) -> tuple[bool, bytes]:
    digest = minotaurx_controller(
        organism,
        block_header,
        nonce,
    )
    return int.from_bytes(digest, "big") <= target, digest


# ============================================================
# CYTHAN VECTOR
# ============================================================

def cythan_vector() -> dict:

    vector = blake3_256(
        b"CYTHAN|VECTOR|"
        + CHAIN_ID.encode()
        + b"|"
        + VECTOR_KEY
    )

    return {
        "vector": vector,
        "joaat": joaat(vector),
    }


# ============================================================
# CYTHANIZE
# ============================================================

def cythanize(
    payload: bytes,
    previous: bytes = b"\x00" * 32,
) -> dict:

    vector_data = cythan_vector()

    vector = vector_data["vector"]
    vector_joaat = vector_data["joaat"]

    joaat_bytes = vector_joaat.to_bytes(
        4,
        "big",
    )

    state = blake3_256(
        b"CYTHAN|STATE|"
        + payload
        + previous
        + vector
        + joaat_bytes
    )

    sha_state = double_sha256(
        b"CYTHAN|SHA256|"
        + state
    )

    scrypt_state = scrypt256(
        b"CYTHAN|SCRYPT|"
        + sha_state
    )

    commitment = blake3_256(
        b"CYTHAN|COMMITMENT|"
        + vector
        + joaat_bytes
        + state
        + sha_state
        + scrypt_state
    )

    return {
        "vector": vector.hex(),
        "joaat": f"{vector_joaat:08x}",
        "state": state.hex(),
        "sha256": sha_state.hex(),
        "scrypt": scrypt_state.hex(),
        "commitment": commitment.hex(),
    }


# ============================================================
# TRANSMOGRIFY
# ============================================================

def transmogrify(
    payload: bytes,
    previous: bytes = b"\x00" * 32,
) -> dict:

    first = cythanize(
        payload,
        previous,
    )

    transformed = canonical({
        "type": "CYTHAN-TRANSMOGRIFICATION",
        "network": NETWORK,
        "chain_id": CHAIN_ID,
        "input": payload.hex(),
        "cythan": first,
    })

    second = cythanize(
        transformed,
        bytes.fromhex(
            first["commitment"]
        ),
    )

    return {
        "type": "TRANSMOGRIFIED-CYTHAN",
        "input": payload.hex(),
        "first": first,
        "final": second,
    }


# ============================================================
# KILL-BLOCK GUARD
# ============================================================

KILL_BLOCK_ON_JOATT_TX_FAILURE = True

class KillBlock(RuntimeError):
    """Raised when JOATT fails to commit the exact transaction set."""


class JoaatDecisionKill(KillBlock):
    """A deliberate JOAAT INDEMNIFY/KILL decision that restarts the search."""


def joatt_loads_transactions(payload: bytes, transactions: list) -> bool:
    """Fail closed unless the canonical JOATT payload contains the exact tx set."""
    try:
        decoded = json.loads(payload.decode("utf-8"))
    except Exception:
        return False

    def contains(value):
        if isinstance(value, dict):
            if value.get("transactions") == transactions:
                return True
            return any(contains(v) for v in value.values())
        if isinstance(value, list):
            return any(contains(v) for v in value)
        return False

    return contains(decoded)


# ============================================================
# JOATT STATE
# ============================================================

def joatt(
    payload: bytes,
    previous_state: bytes = b"\x00" * 32,
) -> dict:

    b3_state = blake3_256(
        b"JOATT|BLAKE3|"
        + CHAIN_ID.encode()
        + previous_state
        + payload
    )

    root = double_sha256(
        b"JOATT|ROOT|"
        + previous_state
        + b3_state
        + payload
    )

    pbkdf = pbkdf2_sha512(
        root,
        b"JOATT|PBKDF2|"
        + CHAIN_ID.encode(),
    )

    scrypt_state = scrypt256(
        pbkdf,
        salt=(
            b"JOATT|SCRYPT|"
            + CHAIN_ID.encode()
        ),
    )

    mixed = blake3_256(
        b"JOATT|MIX|"
        + b3_state
        + root
        + pbkdf
        + scrypt_state
    )

    checksum = blake3_256(
        b"JOATT|CHECKSUM|"
        + mixed
        + root
        + scrypt_state
    )[:4]

    identifier64 = blake3_256(
        b"JOATT|ID64|"
        + checksum
        + mixed
        + previous_state
    )[:8]

    adler = zlib.adler32(mixed) & 0xffffffff

    state256 = blake3_256(
        b"JOATT|STATE256|"
        + b3_state
        + root
        + pbkdf
        + scrypt_state
        + mixed
        + checksum
        + identifier64
        + adler.to_bytes(4, "big")
    )

    return {
        "blake3": b3_state.hex(),
        "root": root.hex(),
        "pbkdf2": pbkdf.hex(),
        "scrypt": scrypt_state.hex(),
        "mix": mixed.hex(),
        "checksum": checksum.hex(),
        "identifier64": identifier64.hex(),
        "adler32": f"{adler:08x}",
        "state256": state256.hex(),
    }


# ============================================================
# BASE58
# ============================================================

def base58_encode(data: bytes) -> str:

    number = int.from_bytes(data, "big")
    encoded = ""

    while number:

        number, remainder = divmod(
            number,
            58,
        )

        encoded = (
            BASE58_ALPHABET[remainder]
            + encoded
        )

    zeroes = (
        len(data)
        - len(data.lstrip(b"\x00"))
    )

    return "1" * zeroes + encoded


def base58_decode(value: str) -> bytes:

    number = 0

    for char in value:

        if char not in BASE58_ALPHABET:
            raise ValueError(
                "invalid Base58 character"
            )

        number = (
            number * 58
            + BASE58_ALPHABET.index(char)
        )

    raw = (
        number.to_bytes(
            (number.bit_length() + 7) // 8,
            "big",
        )
        if number
        else b""
    )

    zeroes = (
        len(value)
        - len(value.lstrip("1"))
    )

    return b"\x00" * zeroes + raw


# ============================================================
# WIF (Wallet Import Format)
# ============================================================
# Standard Bitcoin-compatible Base58Check WIF. This is intentionally
# independent of the custom CYTHANX address checksum.
WIF_MAINNET_PREFIX = b"\x80"
WIF_TESTNET_PREFIX = b"\xef"


def wif_encode(private_key: bytes, *, compressed: bool = True,
               testnet: bool = False) -> str:
    """Encode exactly one 32-byte secp256k1 private key as standard WIF."""
    if not isinstance(private_key, (bytes, bytearray, memoryview)):
        raise TypeError("private_key must be bytes-like")
    private_key = bytes(private_key)
    if len(private_key) != 32:
        raise ValueError("WIF private key must be exactly 32 bytes")
    scalar = int.from_bytes(private_key, "big")
    if not 1 <= scalar < SECP256K1_ORDER:
        raise ValueError("private key is outside the secp256k1 range")
    payload = (WIF_TESTNET_PREFIX if testnet else WIF_MAINNET_PREFIX) + private_key
    if compressed:
        payload += b"\x01"
    return base58_encode(payload + double_sha256(payload)[:4])


def wif_decode(wif: str, *, testnet: bool = False) -> tuple[bytes, bool]:
    """Decode and validate standard WIF; return (private_key, compressed)."""
    if not isinstance(wif, str) or not wif:
        raise ValueError("WIF must be a non-empty string")
    raw = base58_decode(wif)
    if len(raw) not in (37, 38):
        raise ValueError("invalid WIF length")
    payload, checksum = raw[:-4], raw[-4:]
    if double_sha256(payload)[:4] != checksum:
        raise ValueError("invalid WIF checksum")
    expected_prefix = WIF_TESTNET_PREFIX if testnet else WIF_MAINNET_PREFIX
    if payload[:1] != expected_prefix:
        raise ValueError("unexpected WIF network prefix")
    body = payload[1:]
    if len(body) == 33 and body[-1] == 0x01:
        compressed, private_key = True, body[:-1]
    elif len(body) == 32:
        compressed, private_key = False, body
    else:
        raise ValueError("invalid WIF payload")
    scalar = int.from_bytes(private_key, "big")
    if not 1 <= scalar < SECP256K1_ORDER:
        raise ValueError("WIF private key is outside the secp256k1 range")
    return private_key, compressed


# ============================================================
# BITCOIN WIF INDEMNIFICATION / YIELD CLAIM
# ============================================================

BITCOIN_P2PKH_MAINNET_VERSION = b"\x00"


def bitcoin_p2pkh_address_from_private(private_key: bytes, compressed: bool = True) -> str:
    """Derive a standard Bitcoin mainnet P2PKH address from a secp256k1 key."""
    _ensure_cryptography()
    if len(private_key) != 32:
        raise ValueError("Bitcoin private key must be exactly 32 bytes")
    key = ec.derive_private_key(int.from_bytes(private_key, "big"), ec.SECP256K1())
    encoding = serialization.Encoding.X962
    fmt = serialization.PublicFormat.CompressedPoint if compressed else serialization.PublicFormat.UncompressedPoint
    pub = key.public_key().public_bytes(encoding=encoding, format=fmt)
    h160 = hashlib.new("ripemd160", hashlib.sha256(pub).digest()).digest()
    payload = BITCOIN_P2PKH_MAINNET_VERSION + h160
    return base58_encode(payload + double_sha256(payload)[:4])


def _load_bitcoin_indemnities() -> dict:
    if not BITCOIN_INDEMNITY_FILE.exists():
        return {"version": 1, "indemnities": {}}
    try:
        return json.loads(BITCOIN_INDEMNITY_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {"version": 1, "indemnities": {}}


def indemnify_bitcoin_wif(wif: str) -> dict:
    """Validate a Bitcoin mainnet WIF and persist only its non-secret commitment."""
    private_key, compressed = wif_decode(wif, testnet=False)
    address = bitcoin_p2pkh_address_from_private(private_key, compressed)
    commitment = blake3_256(
        b"CYTHANX|BITCOIN|WIF-INDEMNITY|V1|"
        + canonical({"address": address, "compressed": compressed})
    ).hex()
    state = _load_bitcoin_indemnities()
    state.setdefault("indemnities", {})[commitment] = {
        "address": address,
        "compressed": compressed,
        "timestamp": int(time.time()),
    }
    _atomic_write_json(BITCOIN_INDEMNITY_FILE, state)
    # Do not return or persist the private key/WIF.
    return {"commitment": commitment, "address": address, "compressed": compressed}


def bitcoin_yield_transaction(wif: str, height: int, amount_sats: int) -> dict:
    """Create a BTC-denominated yield claim for an indemnified WIF.

    This records a claim in the CYTHANX block. It does NOT mint BTC or broadcast
    a Bitcoin transaction; real BTC settlement requires a funded Bitcoin wallet
    or external payout service.
    """
    if amount_sats <= 0:
        raise ValueError("Bitcoin yield must be positive satoshis")
    indemnity = indemnify_bitcoin_wif(wif)
    return {
        "type": "BITCOIN_YIELD",
        "asset": "BTC",
        "amount_sats": int(amount_sats),
        "recipient": indemnity["address"],
        "wif_indemnity": indemnity["commitment"],
        "height": int(height),
        "timestamp": int(time.time()),
    }


def prepare_bitcoin_yield(height: int) -> dict | None:
    """Optionally prepare a BTC yield claim before block PoW is calculated."""
    if BITCOIN_YIELD_SATS <= 0:
        return None
    wif = os.environ.get(BITCOIN_WIF_ENV)
    if not wif:
        try:
            wif = getpass.getpass("Bitcoin WIF for indemnified yield (blank=none): ").strip()
        except (EOFError, KeyboardInterrupt):
            return None
    if not wif:
        return None
    return bitcoin_yield_transaction(wif, height, BITCOIN_YIELD_SATS)


# ============================================================
# ADDRESS
# ============================================================

def address_checksum(payload: bytes) -> bytes:

    return blake3_256(
        b"CYTHAN|ADDRESS|"
        + payload
    )[:4]


def address_from_pubkey(pubkey: bytes) -> str:

    digest = hashlib.sha256(pubkey).digest()

    ripemd = hashlib.new("ripemd160")
    ripemd.update(digest)

    key_hash = ripemd.digest()

    payload = (
        CYTHAN_ADDRESS_VERSION
        + key_hash
    )

    return base58_encode(
        payload
        + address_checksum(payload)
    )


# ============================================================
# ARGON2ID KEYSTORE
# ============================================================

def _ensure_keystore_crypto() -> None:
    if not _ARGON2_READY:
        raise RuntimeError(
            "Argon2id backend unavailable. Install with: "
            "python3 -m pip install --upgrade argon2-cffi"
        )
    if AESGCM is None:
        raise RuntimeError(
            "AES-GCM backend unavailable. Update cryptography with: "
            "python3 -m pip install --upgrade cryptography"
        )


def _keystore_password() -> bytearray:
    """Read a user-held password without persisting it."""
    value = os.environ.get("CYTHANX_KEYSTORE_PASSWORD")
    if value is None:
        value = getpass.getpass("CYTHANX keystore password: ")
    if not value:
        raise ValueError("keystore password must not be empty")
    return bytearray(value.encode("utf-8"))


def argon2id_derive_key(password: bytes, salt: bytes) -> bytes:
    """Derive a 256-bit KEK from a password and random, non-secret salt."""
    _ensure_keystore_crypto()
    if not password:
        raise ValueError("password must not be empty")
    if len(salt) < 16:
        raise ValueError("Argon2id salt must be at least 16 bytes")
    return hash_secret_raw(
        secret=bytes(password),
        salt=salt,
        time_cost=ARGON2_TIME_COST,
        memory_cost=ARGON2_MEMORY_COST_KIB,
        parallelism=ARGON2_PARALLELISM,
        hash_len=ARGON2_HASH_LEN,
        type=Argon2Type.ID,
    )


def _atomic_write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, indent=2, sort_keys=True), encoding="utf-8")
    try:
        tmp.chmod(0o600)
    except OSError:
        pass
    tmp.replace(path)


def create_keystore(wallet_seed: bytes, password: bytes, *, metadata: dict | None = None) -> dict:
    """Encrypt the wallet seed with an Argon2id-derived AES-256-GCM key."""
    _ensure_keystore_crypto()
    if len(wallet_seed) != 32:
        raise ValueError("wallet seed must be exactly 32 bytes")
    salt = secrets.token_bytes(KEYSTORE_SALT_BYTES)
    nonce = secrets.token_bytes(KEYSTORE_NONCE_BYTES)
    kek = argon2id_derive_key(password, salt)
    try:
        aad = canonical({
            "network": NETWORK,
            "chain_id": CHAIN_ID,
            "version": KEYSTORE_VERSION,
        })
        ciphertext = AESGCM(kek).encrypt(nonce, wallet_seed, aad)
    finally:
        # Best-effort zeroization of Python-owned mutable copies.
        kb = bytearray(kek)
        for i in range(len(kb)):
            kb[i] = 0
    record = {
        "version": KEYSTORE_VERSION,
        "kdf": {
            "name": "Argon2id",
            "time_cost": ARGON2_TIME_COST,
            "memory_cost_kib": ARGON2_MEMORY_COST_KIB,
            "parallelism": ARGON2_PARALLELISM,
            "hash_len": ARGON2_HASH_LEN,
            "salt": salt.hex(),
        },
        "cipher": {
            "name": "AES-256-GCM",
            "nonce": nonce.hex(),
            "aad": aad.hex(),
            "ciphertext": ciphertext.hex(),
        },
        "metadata": metadata or {},
    }
    _atomic_write_json(KEYSTORE_FILE, record)
    return record


def load_keystore(password: bytes) -> bytes:
    """Decrypt and validate the 32-byte wallet seed from the keystore."""
    _ensure_keystore_crypto()
    record = json.loads(KEYSTORE_FILE.read_text(encoding="utf-8"))
    if record.get("version") != KEYSTORE_VERSION:
        raise ValueError("unsupported keystore version")
    kdf = record["kdf"]
    cipher = record["cipher"]
    salt = bytes.fromhex(kdf["salt"])
    nonce = bytes.fromhex(cipher["nonce"])
    ciphertext = bytes.fromhex(cipher["ciphertext"])
    aad = bytes.fromhex(cipher["aad"])
    expected_aad = canonical({
        "network": NETWORK,
        "chain_id": CHAIN_ID,
        "version": KEYSTORE_VERSION,
    })
    if aad != expected_aad:
        raise ValueError("keystore context mismatch")
    kek = argon2id_derive_key(password, salt)
    try:
        seed = AESGCM(kek).decrypt(nonce, ciphertext, aad)
    finally:
        kb = bytearray(kek)
        for i in range(len(kb)):
            kb[i] = 0
    if len(seed) != 32:
        raise ValueError("decrypted wallet seed has invalid length")
    return seed


def load_or_create_secure_wallet_seed(password: bytes | bytearray | None = None) -> bytes:
    """Prefer the Argon2id keystore; migrate the legacy plaintext seed once."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    owned_password = password is None
    password_buf = _keystore_password() if password is None else bytearray(password)
    try:
        if KEYSTORE_FILE.exists():
            return load_keystore(password_buf)

        if WALLET_SEED_FILE.exists():
            seed = bytes.fromhex(WALLET_SEED_FILE.read_text(encoding="utf-8").strip())
            if len(seed) != 32:
                raise ValueError("invalid legacy CYX wallet seed length")
        else:
            seed = secrets.token_bytes(32)

        create_keystore(seed, password_buf, metadata={"source": "wallet-seed"})
        # Remove the legacy plaintext seed after successful encrypted migration.
        if WALLET_SEED_FILE.exists():
            try:
                WALLET_SEED_FILE.unlink()
            except OSError:
                pass
        return seed
    finally:
        if owned_password:
            for i in range(len(password_buf)):
                password_buf[i] = 0


def derive_keystore_from_memory_flush(memory_record: dict, joatt_state: dict | None = None) -> dict:
    """On a KILL_FLUSH, create/update an encrypted keystore and bind its metadata to the flush."""
    password = _keystore_password()
    try:
        seed = load_or_create_secure_wallet_seed(password)
        metadata = {
            "purpose": "JOAAT-KILL-FLUSH",
            "flush": memory_record.get("flush"),
            "memory_index_id": memory_record.get("memory_index_id"),
            "radiant": memory_record.get("radiant"),
            "joaat_state": (joatt_state or {}).get("state256", ""),
            "timestamp": int(time.time()),
        }
        return create_keystore(seed, password, metadata=metadata)
    finally:
        for i in range(len(password)):
            password[i] = 0
        sb = bytearray(seed)
        for i in range(len(sb)):
            sb[i] = 0


# ============================================================
# JOAAT DECISION GATE
# ============================================================

def indemnify_commitment(candidate: dict, state: dict) -> str:
    """Define INDEMNIFY as a deterministic, non-secret candidate commitment."""
    return blake3_256(
        b"CYTHANX|JOAAT|INDEMNIFY|V1|"
        + canonical({"candidate": candidate, "state": state})
    ).hex()


def joaat_decision_prompt(height: int, state: dict) -> str:
    """Prompt once JOAAT is formed: I=indemnify, A=accept share, K=kill+flush."""
    if not JOAAT_PROMPT_ENABLED:
        return JOAAT_DEFAULT_ACTION
    print("\n[JOAAT FORMED]")
    print(f"  height       : {height}")
    print(f"  identifier64 : {state.get('identifier64', '')}")
    print(f"  state256     : {state.get('state256', '')}")
    print("  [I] INDEMNIFY/BLOCK candidate")
    print("  [A] ACCEPT SHARE / continue")
    print("  [K] KILL + MEMORY FLUSH + Argon2id keystore")
    while True:
        try:
            choice = input("JOAAT action [I/A/K]: ").strip().upper()
        except (EOFError, KeyboardInterrupt):
            print("\n[JOAAT] input unavailable; fail-closed to KILL_FLUSH")
            return "K"
        if choice in {"I", "A", "K"}:
            return choice
        print("Enter I, A, or K.")


def execute_joaat_action(action: str, *, height: int, transactions: list, state: dict) -> dict:
    """Execute the selected JOAAT transition without modifying consensus semantics."""
    candidate = {
        "height": height,
        "transactions": transactions,
        "joaat_identifier": state.get("identifier64", ""),
        "joaat_state": state.get("state256", ""),
    }
    if action == "I":
        commitment = indemnify_commitment(candidate, state)
        engine_memory.load("joaat_action", "INDEMNIFY_BLOCK")
        engine_memory.load("indemnify_commitment", commitment)
        record = engine_memory.flush(force=True)
        return {
            "action": "INDEMNIFY_BLOCK",
            "commitment": commitment,
            "memory_flush": record,
            "killed": True,
        }
    if action == "K":
        engine_memory.load("joaat_action", "KILL_FLUSH")
        engine_memory.load("kill_candidate", candidate)
        record = engine_memory.flush(force=True)
        keystore = derive_keystore_from_memory_flush(record, state)
        return {
            "action": "KILL_FLUSH",
            "memory_flush": record,
            "keystore_version": keystore["version"],
            "killed": True,
        }
    if action == "A":
        engine_memory.load("joaat_action", "ACCEPT_SHARE")
        return {"action": "ACCEPT_SHARE", "killed": False}
    raise ValueError("invalid JOAAT action")


# ============================================================
# CYX WALLET / HEIGHT-DERIVED KEYPAIR
# ============================================================

SECP256K1_ORDER = int(
    "FFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141",
    16,
)

# BIP-44/BIP-32 configuration. CYTHANX has no registered SLIP-0044 coin type,
# so the default is the BIP-44 test coin type 1. Change this only when the
# network assigns a formal coin type.
BIP44_PURPOSE = 44
BIP44_COIN_TYPE = 1
BIP44_ACCOUNT = 0
BIP44_CHANGE = 0
BIP44_INDEX = 0
BIP32_SEED_KEY = b"Bitcoin seed"
SEED_VEX_DOMAIN = b"CYTHANX|SEED-VEX|BIP44|V1|"


def seed_vex(accepted_hash: bytes, height: int, nonce: int, previous_hash: str) -> bytes:
    """Derive a deterministic 32-byte post-acceptance seed from the accepted nonce.

    The accepted PoW result is input to a domain-separated BLAKE3 derivation;
    this never changes the PoW target or retroactively makes an invalid nonce
    valid. The result is then suitable as input to the standard BIP-32 master
    key construction used by BIP-44.
    """
    if len(accepted_hash) != 32:
        raise ValueError("accepted_hash must be exactly 32 bytes")
    payload = canonical({
        "height": height,
        "nonce": nonce,
        "previous_hash": previous_hash.lower(),
        "accepted_hash": accepted_hash.hex(),
        "chain_id": CHAIN_ID,
    })
    return blake3_256(SEED_VEX_DOMAIN + payload)


def _bip32_master(seed: bytes) -> tuple[int, bytes]:
    i = hmac.new(BIP32_SEED_KEY, seed, hashlib.sha512).digest()
    key = int.from_bytes(i[:32], "big")
    if not 1 <= key < SECP256K1_ORDER:
        raise ValueError("invalid BIP-32 master key")
    return key, i[32:]


def _bip32_ckd_priv(parent_key: int, parent_chain: bytes, index: int) -> tuple[int, bytes]:
    if not 0 <= index <= 0xffffffff:
        raise ValueError("BIP-32 index out of range")
    if index >= 0x80000000:
        data = b"\x00" + parent_key.to_bytes(32, "big") + index.to_bytes(4, "big")
    else:
        parent = ec.derive_private_key(parent_key, ec.SECP256K1())
        pub = parent.public_key().public_bytes(
            encoding=serialization.Encoding.X962,
            format=serialization.PublicFormat.CompressedPoint,
        )
        data = pub + index.to_bytes(4, "big")
    i = hmac.new(parent_chain, data, hashlib.sha512).digest()
    child = (int.from_bytes(i[:32], "big") + parent_key) % SECP256K1_ORDER
    if child == 0:
        raise ValueError("invalid BIP-32 child key")
    return child, i[32:]


def bip44_private_key(seed: bytes, index: int = BIP44_INDEX) -> tuple[Any, str]:
    """Derive m/44'/coin_type'/account'/change/index using BIP-32 CKDpriv."""
    if len(seed) < 16:
        raise ValueError("BIP-44 seed must contain at least 128 bits")
    key, chain = _bip32_master(seed)
    path = (
        BIP44_PURPOSE | 0x80000000,
        BIP44_COIN_TYPE | 0x80000000,
        BIP44_ACCOUNT | 0x80000000,
        BIP44_CHANGE,
        index,
    )
    for component in path:
        key, chain = _bip32_ckd_priv(key, chain, component)
    return ec.derive_private_key(key, ec.SECP256K1()), (
        f"m/{BIP44_PURPOSE}'/{BIP44_COIN_TYPE}'/{BIP44_ACCOUNT}'/{BIP44_CHANGE}/{index}"
    )


def bip44_keypair_from_accepted(accepted_hash: bytes, height: int, nonce: int, previous_hash: str) -> dict[str, str]:
    """Create the BIP-44 wallet identity only after an accepted PoW nonce."""
    _ensure_cryptography()
    vex_seed = seed_vex(accepted_hash, height, nonce, previous_hash)
    private_key, path = bip44_private_key(vex_seed)
    public_key = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.CompressedPoint,
    )
    private_bytes = private_key.private_numbers().private_value.to_bytes(32, "big")
    return {
        "seed_vex": vex_seed.hex(),
        "path": path,
        "private_key": private_bytes.hex(),
        "wif": wif_encode(private_bytes, compressed=True, testnet=False),
        "public_key": public_key.hex(),
        "address": address_from_pubkey(public_key),
    }


def load_or_create_wallet_seed() -> bytes:
    """Load the wallet seed through the Argon2id/AES-GCM keystore."""
    return load_or_create_secure_wallet_seed()


def cyx_height_private_key(
    height: int,
    previous_hash: str,
    wallet_seed: bytes | None = None,
) -> Any:
    """Derive a real secp256k1 private key for a chain height."""
    _ensure_cryptography()
    if height < 0:
        raise ValueError("height must be non-negative")

    seed = wallet_seed if wallet_seed is not None else load_or_create_wallet_seed()
    if len(seed) != 32:
        raise ValueError("wallet seed must be exactly 32 bytes")

    context = canonical({
        "network": NETWORK,
        "ticker": COIN_TICKER,
        "height": height,
        "previous_hash": previous_hash.lower(),
    })

    for counter in range(256):
        material = hmac.new(
            seed,
            b"CYTHAN|CYX|SECP256K1|HEIGHT|" + context + bytes([counter]),
            hashlib.sha256,
        ).digest()
        scalar = int.from_bytes(material, "big") % SECP256K1_ORDER
        if scalar:
            return ec.derive_private_key(scalar, ec.SECP256K1())

    raise RuntimeError("unable to derive a valid CYX private key")


def cyx_height_keypair(
    height: int,
    previous_hash: str,
    wallet_seed: bytes | None = None,
) -> dict[str, str]:
    """Return private key, compressed public key, and CYX address."""
    _ensure_cryptography()
    private_key = cyx_height_private_key(
        height,
        previous_hash,
        wallet_seed,
    )

    public_key = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.CompressedPoint,
    )

    private_bytes = private_key.private_numbers().private_value.to_bytes(
        32,
        "big",
    )

    return {
        "height": str(height),
        "private_key": private_bytes.hex(),
        "wif": wif_encode(private_bytes, compressed=True, testnet=False),
        "public_key": public_key.hex(),
        "address": address_from_pubkey(public_key),
    }


def validate_address(address: str) -> bool:

    try:

        raw = base58_decode(address)

        if len(raw) != 25:
            return False

        payload = raw[:-4]
        checksum = raw[-4:]

        if payload[:1] != CYTHAN_ADDRESS_VERSION:
            return False

        return checksum == address_checksum(payload)

    except Exception:

        return False



# ============================================================
# CYX-JOB FORMAT v1 — RECONCILED WITH EXISTING SOURCE
# ============================================================
# This adapter does not silently replace the chain's consensus algorithm.
# It serializes work deterministically and delegates PoW to the existing
# CYX consensus/share implementation when one is present.

CYX_JOB_VERSION = 1
CYX_JOB_PROTOCOL = "CYX-JOB/1"
CYX_JOB_NONCE_SIZE = 4


def cyx_job_id(height, prevhash, ntime, template_id=""):
    material = canonical({
        "protocol": CYX_JOB_PROTOCOL,
        "height": int(height),
        "prevhash": str(prevhash).lower(),
        "ntime": int(ntime),
        "template_id": str(template_id),
    })
    return double_sha256(material).hex()[:16]


def cyx_job_header(job, nonce):
    """Canonical, deterministic CYX work header."""
    nonce = int(nonce)
    if not 0 <= nonce <= 0xffffffff:
        raise ValueError("nonce must be uint32")

    return canonical({
        "protocol": CYX_JOB_PROTOCOL,
        "version": int(job["version"]),
        "network": str(job["network"]),
        "height": int(job["height"]),
        "prevhash": str(job["prevhash"]).lower(),
        "coinbase": str(job.get("coinbase", "")),
        "transactions": job.get("transactions", []),
        "target": str(job["target"]).lower(),
        "difficulty": int(job["difficulty"]),
        "ntime": int(job["ntime"]),
        "nonce": nonce,
    })


def make_cyx_job(height, prevhash, target, difficulty,
                 coinbase="", transactions=None, ntime=None,
                 template_id=""):
    if not re.fullmatch(r"[0-9a-fA-F]{64}", str(prevhash)):
        raise ValueError("prevhash must be 64 hex characters")
    if not re.fullmatch(r"[0-9a-fA-F]{64}", str(target)):
        raise ValueError("target must be 64 hex characters")

    now = int(time.time()) if ntime is None else int(ntime)

    job = {
        "protocol": CYX_JOB_PROTOCOL,
        "version": CYX_JOB_VERSION,
        "job_id": cyx_job_id(height, prevhash, now, template_id),
        "network": NETWORK,
        "height": int(height),
        "prevhash": str(prevhash).lower(),
        "coinbase": str(coinbase),
        "transactions": list(transactions or []),
        "target": str(target).lower(),
        "difficulty": int(difficulty),
        "ntime": now,
        "nonce_start": 0,
        "nonce_size": CYX_JOB_NONCE_SIZE,
    }
    cyx_job_header(job, 0)
    return job


def cyx_consensus_digest(job, nonce):
    """
    Reconciliation hook.

    The uploaded source does not expose a function named scrypt_256, so this
    function deliberately uses the existing share/hash function if present.
    It raises instead of inventing a different consensus algorithm.
    """
    candidates = (
        "hash_pow",
        "pow_hash",
        "calculate_hash",
        "share_hash",
        "hash_share",
    )

    header = cyx_job_header(job, nonce)
    for name in candidates:
        fn = globals().get(name)
        if callable(fn):
            try:
                return fn(header)
            except TypeError:
                try:
                    return fn(header.hex())
                except TypeError:
                    continue

    raise RuntimeError(
        "CYX consensus hash is not exposed by the uploaded source. "
        "Bind cyx_consensus_digest() to the existing consensus function "
        "before accepting mining shares."
    )


def cyx_validate_share(job, nonce):
    digest = cyx_consensus_digest(job, nonce)
    if isinstance(digest, str):
        digest = bytes.fromhex(digest)

    if not isinstance(digest, (bytes, bytearray)) or len(digest) != 32:
        raise ValueError("CYX consensus digest must be exactly 32 bytes")

    value = int.from_bytes(digest, "big")
    target = int(job["target"], 16)

    return {
        "job_id": job["job_id"],
        "nonce": f"{int(nonce):08x}",
        "hash": bytes(digest).hex(),
        "target": f"{target:064x}",
        "accepted": value <= target,
        "block_candidate": value <= target,
    }


def cyx_stratum_job(job):
    """Compact payload for mining.notify."""
    return {
        "job_id": job["job_id"],
        "height": job["height"],
        "prevhash": job["prevhash"],
        "coinbase": job["coinbase"],
        "transactions": job["transactions"],
        "target": job["target"],
        "difficulty": job["difficulty"],
        "ntime": job["ntime"],
        "nonce_size": job["nonce_size"],
        "algo": "CYX-CONSENSUS",
        "protocol": CYX_JOB_PROTOCOL,
    }


def cyx_job_self_test():
    job = make_cyx_job(
        height=1,
        prevhash="00" * 32,
        target="ff" * 32,
        difficulty=1,
        coinbase="CYX-TEST",
        transactions=[],
        ntime=1,
        template_id="self-test",
    )
    # Serialization test is safe even when the source lacks its consensus hook.
    encoded = cyx_job_header(job, 0)
    if not isinstance(encoded, bytes) or not encoded:
        raise RuntimeError("CYX-job serialization self-test failed")
    return job

# ============================================================
# TRANSACTIONS
# ============================================================

def transaction_id(transaction: dict) -> str:

    body = dict(transaction)
    body.pop("txid", None)

    return double_sha256(
        canonical(body)
    ).hex()


def make_transaction(
    sender: str,
    recipient: str,
    amount: int,
) -> dict:

    if amount <= 0:
        raise ValueError(
            "amount must be positive"
        )

    if not validate_address(recipient):
        raise ValueError(
            "invalid recipient address"
        )

    tx = {
        "sender": sender,
        "recipient": recipient,
        "amount": amount,
        "timestamp": time.time(),
    }

    tx["txid"] = transaction_id(tx)

    return tx


# ============================================================
# ENIGMA FIRST-BLOCK ENGINE
# ============================================================

def enigma_engine(header: dict) -> dict[str, Any]:
    """Couple BLAKE3, secp256k1/cryptography, and X11 into nonce ordering.

    The result is a search-order commitment, not a shortcut around PoW.
    Every candidate is still required to satisfy the canonical network target.
    """
    _ensure_cryptography()
    material = canonical({
        "domain": ENIGMA_DOMAIN.hex(),
        "height": header["height"],
        "previous_hash": header["previous_hash"],
        "transactions": header["transactions"],
        "target": header["target"],
    })

    # BLAKE3 establishes the engine seed.
    seed = blake3_rapid(ENIGMA_DOMAIN + material)

    # cryptography/secp256k1 contributes a public-key-derived mixing value.
    scalar = int.from_bytes(seed, "big") % (1 << 256)
    scalar = scalar % 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
    if scalar == 0:
        scalar = 1
    key = ec.derive_private_key(scalar, ec.SECP256K1())
    pub = key.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.CompressedPoint,
    )

    # X11 adds the reference multi-hash stage to the engine state.
    x11 = x11_256(seed + pub)
    mixed = hmac.new(seed, ENIGMA_DOMAIN + pub + x11, hashlib.sha256).digest()
    final = blake3_rapid(x11 + mixed + seed)

    # Odd stride is coprime with 2^32, so the traversal covers the full
    # uint32 nonce space exactly once if it runs to exhaustion.
    start = int.from_bytes(final[:4], "big")
    stride = int.from_bytes(final[4:8], "big") | 1
    commitment = blake3_rapid(seed + pub + x11 + final).hex()
    return {
        "seed": seed.hex(),
        "public_key": pub.hex(),
        "x11": x11.hex(),
        "mixed": mixed.hex(),
        "final": final.hex(),
        "start_nonce": start,
        "stride": stride,
        "commitment": commitment,
    }



# ============================================================
# ENGINE MEMORY / RADIANT FLUSH LAYER
# ============================================================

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

        header = canonical(self.header())

        # Genesis remains unchanged. For the first mined block, the Enigma
        # commitment is part of the canonical header; Scrypt remains the
        # authoritative consensus hash.
        if self.enigma_commitment:
            enigma_digest = bytes.fromhex(self.enigma_commitment)
            header["enigma_mix"] = blake3_rapid(
                ENIGMA_DOMAIN + enigma_digest + canonical(header)
            ).hex()
        return scrypt256(
            canonical(header),
            salt=canonical(header),
        )

    def calculate_hash(self) -> str:
        return self.hash_bytes().hex()

    def mine(self, *, target_override: int | None = None, timeout_no_append: bool = False) -> bool:

        targets = build_targets(int(self.target, 16))
        network_target = targets["network"] if target_override is None else int(target_override)
        controller_target = targets["controller"] if target_override is None else min(targets["controller"], int(target_override))
        share_baseline = accepted_share_count()
        share_timeout_triggered = False
        started = time.monotonic()

        organism = cythanx_organism_state(
            self.height, self.previous_hash, self.transactions, 0,
        )

        attempts = 0

        while RUNNING:
            elapsed = time.monotonic() - started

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
    ) -> tuple[bool, bool, bool]:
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
            return False, True, False
        except KillBlock as exc:
            print(f"[KILL-BLOCK] height={height} reason={exc}")
            return False, False, False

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

        if not block.mine(target_override=target if timeout_fallback else None, timeout_no_append=timeout_fallback):
            if block.kill_sequestered:
                if int(block.target, 16) != SEQUESTER_TARGET:
                    print("[KILL-LOAD] sequester did not target 0; re-querying JOATT")
                    _, requery_state = self.build_state(transactions)
                    engine_memory.load("joatt_requery_state", requery_state["state256"])
                    engine_memory.load("joatt_requery_identifier", requery_state["identifier64"])
                    engine_memory.flush(force=True)
                    return False, True, False
                _, requery_state = self.build_state(transactions)
                engine_memory.load("joatt_requery_state", requery_state["state256"])
                engine_memory.load("joatt_requery_identifier", requery_state["identifier64"])
                engine_memory.flush(force=True)
                return False, True, False
            if timeout_fallback:
                print("[JOAAT] target-0 fallback ended; candidate discarded; chain unchanged")
                return False, False, True
            return False, False, False

        elapsed = time.monotonic() - started

        if timeout_fallback:
            print("[JOAAT] target-0 candidate found; DISCARDING (never append)")
            return False, False, True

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
        return True, False, False

    def mine_block(self) -> bool:
        """Mine normally; on a 10-second share drought, run the explicit JOAAT fallback."""
        kill_count = 0
        while RUNNING:
            mined, killed, share_timeout = self._mine_block_attempt()
            if mined:
                return True
            if share_timeout:
                # Rebuild the candidate from the same validated tip. The fallback
                # is explicitly non-appending and therefore cannot alter chain height.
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

        print(
            f"[{'CONTROL' if control else 'P2P'}] "
            f"disconnected {peer}"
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


def start_network(chain):

    try:

        asyncio.run(
            network_servers(chain)
        )

    except OSError as error:

        print(
            "[NETWORK ERROR]",
            error,
        )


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
    """Fail early with actionable diagnostics for missing Python dependencies."""
    missing = []
    for module in ("blake3", "cryptography", "argon2"):
        try:
            __import__(module)
        except Exception as exc:
            missing.append(f"{module}: {exc}")
    if missing:
        raise RuntimeError(
            "Missing/broken Linux Python dependencies:\n  "
            + "\n  ".join(missing)
            + "\nInstall with: python3 -m pip install --upgrade blake3 cryptography argon2-cffi x11_hash"
        )


def automate():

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

    # Verify both native cryptographic backends before node startup.
    check_linux_dependencies()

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


def mutate_joatt_for_session(previous_joatt: bytes, session_nonce: bytes, counter: int) -> bytes:
    payload = (
        b"CYTHANX|JOATT|SESSION-MUTATION|V1|"
        + previous_joatt
        + session_nonce
        + counter.to_bytes(8, "big")
    )
    return hashlib.sha256(payload).digest()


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
    """Interactive startup; launching CYX does not automatically mine."""
    if NETWORK_MODE != "MAINNET":
        raise RuntimeError("mainnet configuration is disabled")
    if CONSENSUS_POW != "SCRYPT":
        raise RuntimeError("unsupported consensus configuration")

    chain = CythanMainnet()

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
        print("[MINING] beginning")
        automate()
        return

    print("[PAYLOAD] not started")
    print("[GENESIS] querying for mutated JOAAT...")
    mutation = query_genesis_for_mutated_joatt(chain)

    if mutation is None:
        kill_block_without_mining("Genesis contains no mutated JOAAT")
        return

    print(f"[GENESIS] mutated JOAAT={mutation.hex()}")
    print("[JOAAT] force-start state selected from Genesis mutation")
    engine_memory.load("forced_joatt_mutation", mutation.hex())
    engine_memory.flush(force=True)

    # Force-start means select the mutation as session state; it does not
    # bypass the existing Scrypt consensus requirement.
    automate()


# ============================================================
# ENTRY POINT
# ============================================================

if __name__ == "__main__":
    interactive_start()
