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
    pip install blake3 cryptography x11_hash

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

from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any

from blake3 import blake3

# Cryptography is deliberately lazy-loaded. It is not initialized during
# module import; deployment initializes it only after BLAKE3 has been invoked.
serialization = None
ec = None
_CRYPTOGRAPHY_READY = False


def _ensure_cryptography() -> None:
    """Initialize cryptography only after BLAKE3 has been invoked."""
    global serialization, ec, _CRYPTOGRAPHY_READY

    if _CRYPTOGRAPHY_READY:
        return

    if not _BLAKE3_INVOKED:
        raise RuntimeError(
            "cryptography initialization is deferred until BLAKE3 is invoked"
        )

    from cryptography.hazmat.primitives import serialization as _serialization
    from cryptography.hazmat.primitives.asymmetric import ec as _ec

    serialization = _serialization
    ec = _ec
    _CRYPTOGRAPHY_READY = True


_BLAKE3_INVOKED = False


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

# Public P2P
P2P_HOST = "0.0.0.0"
P2P_PORT = 8443

# Local administration
CONTROL_HOST = "127.0.0.1"
CONTROL_PORT = 8444

# LOCAL INTERNAL SHARE SERVER
SHARE_HOST = "127.0.0.1"
SHARE_PORT = 3333
SHARE_TARGET_DIVISOR = 1024
CONTROLLER_TARGET_DIVISOR = 1024
SHARE_STATE_FILE = DATA_DIR / "shares.json"

# Deterministic "miracle" milestone layer. It does not mint funds,
# bypass consensus, or alter block validity.
MIRACLE_VERSION = "1.0"
MIRACLE_DOMAIN = b"CYTHANX|MIRACLE|V1|"
MIRACLE_DIFFICULTY = 20
MIRACLE_STATE_FILE = DATA_DIR / "miracles.json"

TARGET_BLOCK_TIME = 60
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
    """Invoke BLAKE3 and mark the dependency boundary as crossed."""
    global _BLAKE3_INVOKED
    digest = blake3(data).digest(length=32)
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
# CYX WALLET / HEIGHT-DERIVED KEYPAIR
# ============================================================

SECP256K1_ORDER = int(
    "FFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141",
    16,
)


def load_or_create_wallet_seed() -> bytes:
    """Load the persistent CYX wallet seed or create it once."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)

    if WALLET_SEED_FILE.exists():
        seed = bytes.fromhex(
            WALLET_SEED_FILE.read_text(encoding="utf-8").strip()
        )
        if len(seed) != 32:
            raise ValueError("invalid CYX wallet seed length")
        return seed

    seed = secrets.token_bytes(32)
    WALLET_SEED_FILE.write_text(seed.hex() + "\n", encoding="utf-8")
    try:
        WALLET_SEED_FILE.chmod(0o600)
    except OSError:
        pass
    return seed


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
# BLOCK
# ============================================================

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
    nonce: int = 0
    hash: str = ""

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
            "nonce": self.nonce,
        }

    def hash_bytes(self) -> bytes:

        header = canonical(self.header())

        # Existing genesis hashing remains unchanged so the established
        # genesis block/hash is preserved. X11 is selected explicitly for the
        # height-0 share-test path below; subsequent block consensus remains
        # canonical Scrypt.
        return scrypt256(
            header,
            salt=header,
        )

    def calculate_hash(self) -> str:
        return self.hash_bytes().hex()

    def mine(self) -> bool:

        targets = build_targets(int(self.target, 16))
        network_target = targets["network"]
        controller_target = targets["controller"]

        # The organism commitment is already in the header. Reconstruct the
        # deterministic organism state and feed it to the controller.
        organism = cythanx_organism_state(
            self.height,
            self.previous_hash,
            self.transactions,
            0,
        )

        while RUNNING:

            header = self.header()

            ok, controller_digest = minotaurx_meets_target(
                organism,
                header,
                self.nonce,
                controller_target,
            )

            if ok:
                # Preserve CYTHAN's existing Scrypt consensus hash.
                # MinotaurX is the controller/selection layer.
                digest = self.hash_bytes()

                if target_meets(digest, network_target):
                    self.hash = digest.hex()
                    return True

            self.nonce += 1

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

    def build_state(self, transactions):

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

        state = joatt(
            state_payload,
            previous_state,
        )

        return transformed["final"], state

    # --------------------------------------------------------
    # MINING
    # --------------------------------------------------------

    def mine_block(self) -> bool:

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

        if not self.validate_transactions(
            transactions,
            height,
        ):
            raise RuntimeError(
                "invalid transaction set"
            )

        cythan, state = self.build_state(
            transactions
        )

        target = self.current_target()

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
        )

        print(
            f"[MINING] height={height} "
            f"target={block.target}"
        )

        started = time.monotonic()

        if not block.mine():
            return False

        elapsed = (
            time.monotonic()
            - started
        )

        self.chain.append(block)
        self.pending.clear()

        self.save()
        self.save_state(state)

        print(
            f"[BLOCK] {block.height} "
            f"nonce={block.nonce} "
            f"time={elapsed:.3f}s"
        )

        print("[HASH]", block.hash)

        return True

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

        # A share is accounting evidence, not automatically a block.
        block_candidate = target_meets(digest, targets["network"])

        return {
            "ok": True,
            "accepted": True,
            "worker": worker,
            "hash": digest.hex(),
            "block_candidate": block_candidate,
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

    print(
        f"[P2P]     listening "
        f"{P2P_HOST}:{P2P_PORT}"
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
    """Force cryptography initialization during application deployment.

    The deployment boundary intentionally performs a BLAKE3 operation first,
    then loads cryptography.
    """
    blake3_256(b"CYTHANX|CRYPTOGRAPHY|DEPLOY|V1")
    _ensure_cryptography()


def automate():

    if NETWORK_MODE != "MAINNET":
        raise RuntimeError("mainnet configuration is disabled")

    if CONSENSUS_POW != "SCRYPT":
        raise RuntimeError("unsupported consensus configuration")

    # Deployment boundary: BLAKE3 is invoked before cryptography is loaded.
    deploy_cryptography()

    chain = CythanMainnet()

    network_thread = threading.Thread(
        target=start_network,
        args=(chain,),
        daemon=True,
        name="cythan-network",
    )

    network_thread.start()

    vector = cythan_vector()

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


# ============================================================
# ENTRY POINT
# ============================================================

if __name__ == "__main__":
    automate()