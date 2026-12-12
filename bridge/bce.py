"""BCE1 (Bluecarrel Encrypted Container v1) encryptor and decryptor.

Implements byte-for-byte compatible NIST P-256 ECDH + AES-256-GCM container
encryption for both 1-bit pagebooks (payloadType=1) and EPUB files (payloadType=2).
All multi-byte integers are little-endian.
"""

from __future__ import annotations

import hashlib
import os
import struct
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Iterator, Optional, Sequence

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

BCE_MAGIC = b"BCE1"
PAYLOAD_PAGEBOOK = 1
PAYLOAD_EPUB = 2

FLAG_ZLIB = 0x01
FLAG_COMPLETE = 0x02

PUBKEY_LEN = 65
NONCE_PREFIX_LEN = 8
BOOK_KEY_LEN = 32
GCM_TAG_LEN = 16
WRAPPED_KEY_LEN = BOOK_KEY_LEN + GCM_TAG_LEN  # 48 bytes
WRAP_NONCE = b"\x00" * 12
WRAP_KDF_PREFIX = b"BCE1|WRAP|"
WRAP_KEY_AAD = b"BCE1|KEY"
CHUNK_AAD_PREFIX = b"BCE1|CHUNK|"

MAX_META_TEXT_BYTES = 256
HEADER_FIXED_BASE = 149  # 147 bytes before title + 2 bytes for authorLen
DEFAULT_EPUB_CHUNK_SIZE = 65536

# Header prefix up to and including titleLen:
# magic(4) headerLen(H) payloadType(B) flags(B) ephemeralPubKey(65s)
# bookNoncePrefix(8s) wrappedBookKey(48s) width(H) height(H)
# chunkCount(I) originalSize(Q) titleLen(H) -> 147 bytes
_HEADER_PREFIX_STRUCT = struct.Struct("<4sHBB65s8s48sHHIQH")
_U16_STRUCT = struct.Struct("<H")
_U32_STRUCT = struct.Struct("<I")
_CHUNK_DIR_ENTRY_STRUCT = struct.Struct("<QII")

assert _HEADER_PREFIX_STRUCT.size == 147
assert _CHUNK_DIR_ENTRY_STRUCT.size == 16


class BceError(ValueError):
    """Raised when BCE1 inputs or binary structures are invalid."""


@dataclass(frozen=True)
class BceChunkMeta:
    file_offset: int
    cipher_len: int
    plain_len: int


@dataclass(frozen=True)
class BceHeader:
    header_len: int
    payload_type: int
    flags: int
    ephemeral_pub_key: bytes
    book_nonce_prefix: bytes
    wrapped_book_key: bytes
    width: int
    height: int
    chunk_count: int
    original_size: int
    title: str
    author: str


@dataclass(frozen=True)
class BceDecrypted:
    header: BceHeader
    chunks: list[bytes]
    book_key: bytes

    @property
    def epub_bytes(self) -> bytes:
        if self.header.payload_type != PAYLOAD_EPUB:
            raise BceError("Container is not an EPUB payload")
        return b"".join(self.chunks)


def truncate_utf8(text: str, max_bytes: int = MAX_META_TEXT_BYTES) -> bytes:
    """Encode string as UTF-8 and truncate to <= max_bytes on character boundaries."""
    raw = (text or "").encode("utf-8")
    if len(raw) <= max_bytes:
        return raw
    end = max_bytes
    # Avoid splitting a multi-byte UTF-8 sequence (continuation bytes are 10xxxxxx).
    while end > 0 and (raw[end] & 0xC0) == 0x80:
        end -= 1
    return raw[:end]


def load_p256_public_key(pub_bytes: bytes) -> ec.EllipticCurvePublicKey:
    """Validate and load a 65-byte uncompressed NIST P-256 public key."""
    if not isinstance(pub_bytes, (bytes, bytearray)) or len(pub_bytes) != PUBKEY_LEN:
        raise BceError(f"Expected {PUBKEY_LEN}-byte uncompressed P-256 public key")
    if pub_bytes[0] != 0x04:
        raise BceError("P-256 public key must be uncompressed (0x04 prefix)")
    try:
        return ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), bytes(pub_bytes))
    except ValueError as exc:
        raise BceError(f"Invalid P-256 public key point: {exc}") from exc


def export_p256_public_key(pub_key: ec.EllipticCurvePublicKey) -> bytes:
    """Serialize a NIST P-256 public key to 65-byte uncompressed X9.62 format."""
    raw = pub_key.public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    if len(raw) != PUBKEY_LEN or raw[0] != 0x04:
        raise BceError("Failed to export 65-byte uncompressed P-256 public key")
    return raw


def parse_recipient_pubkey_hex(pubkey_hex: str) -> bytes:
    """Parse and validate a 130-hex-character uncompressed P-256 public key."""
    cleaned = (pubkey_hex or "").strip()
    if len(cleaned) != PUBKEY_LEN * 2:
        raise BceError(f"recipientPubKey must be {PUBKEY_LEN * 2} hex characters")
    try:
        raw = bytes.fromhex(cleaned)
    except ValueError as exc:
        raise BceError("recipientPubKey must be valid hexadecimal") from exc
    load_p256_public_key(raw)
    return raw


def generate_p256_keypair() -> tuple[ec.EllipticCurvePrivateKey, bytes]:
    """Generate a fresh NIST P-256 keypair and return (private_key, 65-byte pubkey)."""
    priv = ec.generate_private_key(ec.SECP256R1())
    return priv, export_p256_public_key(priv.public_key())


def private_key_from_raw_bytes(priv_bytes: bytes) -> ec.EllipticCurvePrivateKey:
    """Construct a NIST P-256 private key from a 32-byte big-endian scalar."""
    if len(priv_bytes) != 32:
        raise BceError("P-256 private scalar must be 32 bytes")
    scalar = int.from_bytes(priv_bytes, "big")
    if scalar <= 0:
        raise BceError("Invalid P-256 private scalar")
    return ec.derive_private_key(scalar, ec.SECP256R1())


def derive_wrap_key(shared_x: bytes, ephemeral_pub_bytes: bytes, recipient_pub_bytes: bytes) -> bytes:
    """Derive 32-byte AES-256-GCM wrapKey per BCE1 specification."""
    if len(shared_x) != 32:
        raise BceError(f"Expected 32-byte ECDH shared X, got {len(shared_x)}")
    if len(ephemeral_pub_bytes) != PUBKEY_LEN or len(recipient_pub_bytes) != PUBKEY_LEN:
        raise BceError("Public keys must be 65 bytes uncompressed")
    kdf_input = WRAP_KDF_PREFIX + shared_x + ephemeral_pub_bytes + recipient_pub_bytes
    if len(kdf_input) != 172:
        raise BceError(f"Unexpected wrap KDF input length: {len(kdf_input)}")
    return hashlib.sha256(kdf_input).digest()


def wrap_book_key(
    book_key: bytes,
    recipient_pub_bytes: bytes,
    ephemeral_priv: Optional[ec.EllipticCurvePrivateKey] = None,
) -> tuple[bytes, bytes]:
    """Wrap a 32-byte bookKey to recipientPubKey; returns (ephemeralPubKey, wrappedBookKey)."""
    if len(book_key) != BOOK_KEY_LEN:
        raise BceError(f"bookKey must be {BOOK_KEY_LEN} bytes")
    recipient_pub = load_p256_public_key(recipient_pub_bytes)
    eph_priv = ephemeral_priv or ec.generate_private_key(ec.SECP256R1())
    eph_pub_bytes = export_p256_public_key(eph_priv.public_key())
    shared_x = eph_priv.exchange(ec.ECDH(), recipient_pub)
    wrap_key = derive_wrap_key(shared_x, eph_pub_bytes, recipient_pub_bytes)
    wrapped = AESGCM(wrap_key).encrypt(WRAP_NONCE, book_key, WRAP_KEY_AAD)
    if len(wrapped) != WRAPPED_KEY_LEN:
        raise BceError(f"Unexpected wrappedBookKey length: {len(wrapped)}")
    return eph_pub_bytes, wrapped


def unwrap_book_key(
    wrapped_book_key: bytes,
    ephemeral_pub_bytes: bytes,
    recipient_priv: ec.EllipticCurvePrivateKey,
) -> bytes:
    """Unwrap a 48-byte wrappedBookKey using recipient's P-256 private key."""
    if len(wrapped_book_key) != WRAPPED_KEY_LEN:
        raise BceError(f"wrappedBookKey must be {WRAPPED_KEY_LEN} bytes")
    ephemeral_pub = load_p256_public_key(ephemeral_pub_bytes)
    recipient_pub_bytes = export_p256_public_key(recipient_priv.public_key())
    shared_x = recipient_priv.exchange(ec.ECDH(), ephemeral_pub)
    wrap_key = derive_wrap_key(shared_x, ephemeral_pub_bytes, recipient_pub_bytes)
    try:
        book_key = AESGCM(wrap_key).decrypt(WRAP_NONCE, wrapped_book_key, WRAP_KEY_AAD)
    except InvalidTag as exc:
        raise BceError("Failed to unwrap bookKey: authentication tag mismatch") from exc
    if len(book_key) != BOOK_KEY_LEN:
        raise BceError(f"Unwrapped bookKey length mismatch: {len(book_key)}")
    return book_key


def chunk_nonce(book_nonce_prefix: bytes, index: int) -> bytes:
    if len(book_nonce_prefix) != NONCE_PREFIX_LEN:
        raise BceError(f"bookNoncePrefix must be {NONCE_PREFIX_LEN} bytes")
    if index < 0 or index > 0xFFFFFFFF:
        raise BceError("Chunk index out of uint32 range")
    return book_nonce_prefix + _U32_STRUCT.pack(index)


def chunk_aad(index: int) -> bytes:
    if index < 0 or index > 0xFFFFFFFF:
        raise BceError("Chunk index out of uint32 range")
    return CHUNK_AAD_PREFIX + _U32_STRUCT.pack(index)


def encode_header(
    *,
    payload_type: int,
    flags: int,
    ephemeral_pub_key: bytes,
    book_nonce_prefix: bytes,
    wrapped_book_key: bytes,
    width: int,
    height: int,
    chunk_count: int,
    original_size: int,
    title: str = "",
    author: str = "",
) -> bytes:
    """Serialize a BCE1 binary header."""
    if payload_type not in (PAYLOAD_PAGEBOOK, PAYLOAD_EPUB):
        raise BceError(f"Unsupported payloadType: {payload_type}")
    if len(ephemeral_pub_key) != PUBKEY_LEN:
        raise BceError("ephemeralPubKey must be 65 bytes")
    if len(book_nonce_prefix) != NONCE_PREFIX_LEN:
        raise BceError("bookNoncePrefix must be 8 bytes")
    if len(wrapped_book_key) != WRAPPED_KEY_LEN:
        raise BceError("wrappedBookKey must be 48 bytes")

    title_bytes = truncate_utf8(title, MAX_META_TEXT_BYTES)
    author_bytes = truncate_utf8(author, MAX_META_TEXT_BYTES)
    header_len = HEADER_FIXED_BASE + len(title_bytes) + len(author_bytes)

    prefix = _HEADER_PREFIX_STRUCT.pack(
        BCE_MAGIC,
        header_len,
        payload_type,
        flags & 0xFF,
        ephemeral_pub_key,
        book_nonce_prefix,
        wrapped_book_key,
        width,
        height,
        chunk_count,
        original_size,
        len(title_bytes),
    )
    return prefix + title_bytes + _U16_STRUCT.pack(len(author_bytes)) + author_bytes


def parse_header(data: bytes) -> tuple[BceHeader, list[BceChunkMeta]]:
    """Parse BCE1 header and chunk directory without decrypting payloads."""
    if len(data) < HEADER_FIXED_BASE:
        raise BceError(f"Data too short for BCE1 header ({len(data)} bytes)")

    (
        magic,
        header_len,
        payload_type,
        flags,
        ephemeral_pub_key,
        book_nonce_prefix,
        wrapped_book_key,
        width,
        height,
        chunk_count,
        original_size,
        title_len,
    ) = _HEADER_PREFIX_STRUCT.unpack_from(data, 0)

    if magic != BCE_MAGIC:
        raise BceError(f"Invalid BCE1 magic: {magic!r}")
    if payload_type not in (PAYLOAD_PAGEBOOK, PAYLOAD_EPUB):
        raise BceError(f"Unknown BCE1 payloadType: {payload_type}")
    if title_len > MAX_META_TEXT_BYTES:
        raise BceError(f"titleLen exceeds maximum ({title_len} > {MAX_META_TEXT_BYTES})")
    if 147 + title_len + 2 > len(data):
        raise BceError("Truncated BCE1 header (title/authorLen)")

    title_end = 147 + title_len
    title = data[147:title_end].decode("utf-8")
    (author_len,) = _U16_STRUCT.unpack_from(data, title_end)
    if author_len > MAX_META_TEXT_BYTES:
        raise BceError(f"authorLen exceeds maximum ({author_len} > {MAX_META_TEXT_BYTES})")

    expected_header_len = HEADER_FIXED_BASE + title_len + author_len
    if header_len != expected_header_len:
        raise BceError(f"headerLen mismatch: got {header_len}, expected {expected_header_len}")
    if header_len > len(data):
        raise BceError("Truncated BCE1 header (author)")

    author_start = title_end + 2
    author = data[author_start : author_start + author_len].decode("utf-8")

    dir_bytes_len = chunk_count * _CHUNK_DIR_ENTRY_STRUCT.size
    if header_len + dir_bytes_len > len(data):
        raise BceError("Truncated BCE1 chunk directory")

    entries: list[BceChunkMeta] = []
    offset = header_len
    for _ in range(chunk_count):
        file_offset, cipher_len, plain_len = _CHUNK_DIR_ENTRY_STRUCT.unpack_from(data, offset)
        if file_offset < header_len + dir_bytes_len:
            raise BceError(f"Chunk fileOffset {file_offset} overlaps header/directory")
        if file_offset + cipher_len + GCM_TAG_LEN > len(data):
            raise BceError(f"Chunk at offset {file_offset} extends past EOF")
        entries.append(BceChunkMeta(file_offset=file_offset, cipher_len=cipher_len, plain_len=plain_len))
        offset += _CHUNK_DIR_ENTRY_STRUCT.size

    header = BceHeader(
        header_len=header_len,
        payload_type=payload_type,
        flags=flags,
        ephemeral_pub_key=ephemeral_pub_key,
        book_nonce_prefix=book_nonce_prefix,
        wrapped_book_key=wrapped_book_key,
        width=width,
        height=height,
        chunk_count=chunk_count,
        original_size=original_size,
        title=title,
        author=author,
    )
    return header, entries


def build_chunk_directory(header_len: int, chunks_meta: Sequence[tuple[int, int]]) -> tuple[bytes, int]:
    """Build chunk directory from list of (cipher_len, plain_len).

    Returns (directory_bytes, total_bce_file_size).
    """
    chunk_count = len(chunks_meta)
    dir_size = chunk_count * _CHUNK_DIR_ENTRY_STRUCT.size
    file_offset = header_len + dir_size
    buf = bytearray(dir_size)
    pos = 0
    for cipher_len, plain_len in chunks_meta:
        _CHUNK_DIR_ENTRY_STRUCT.pack_into(buf, pos, file_offset, cipher_len, plain_len)
        pos += _CHUNK_DIR_ENTRY_STRUCT.size
        file_offset += cipher_len + GCM_TAG_LEN
    return bytes(buf), file_offset


class BcePagebookSession:
    """In-RAM encryption session for streaming 1-bit pagebook capture.

    The raw 32-byte bookKey is kept only in RAM and never written to disk.
    """

    def __init__(
        self,
        recipient_pub_bytes: bytes,
        *,
        title: str = "",
        author: str = "",
        width: int = 480,
        height: int = 800,
        compress: bool = True,
        book_key: Optional[bytes] = None,
        book_nonce_prefix: Optional[bytes] = None,
        ephemeral_priv: Optional[ec.EllipticCurvePrivateKey] = None,
    ) -> None:
        load_p256_public_key(recipient_pub_bytes)
        raw_key = book_key if book_key is not None else os.urandom(BOOK_KEY_LEN)
        nonce_prefix = book_nonce_prefix if book_nonce_prefix is not None else os.urandom(NONCE_PREFIX_LEN)
        if len(raw_key) != BOOK_KEY_LEN:
            raise BceError(f"book_key must be {BOOK_KEY_LEN} bytes")
        if len(nonce_prefix) != NONCE_PREFIX_LEN:
            raise BceError(f"book_nonce_prefix must be {NONCE_PREFIX_LEN} bytes")

        self.recipient_pub_bytes = bytes(recipient_pub_bytes)
        self.title = title
        self.author = author
        self.width = int(width)
        self.height = int(height)
        self.compress = bool(compress)
        self.book_nonce_prefix = bytes(nonce_prefix)
        self._book_key = bytearray(raw_key)
        self._aesgcm: Optional[AESGCM] = AESGCM(bytes(self._book_key))
        self.ephemeral_pub_key, self.wrapped_book_key = wrap_book_key(
            bytes(self._book_key),
            self.recipient_pub_bytes,
            ephemeral_priv=ephemeral_priv,
        )
        self._closed = False

    @property
    def base_flags(self) -> int:
        return FLAG_ZLIB if self.compress else 0

    def public_metadata(self) -> dict[str, object]:
        """Public BCE1 header fields safe to persist in manifest.json (NO secret keys)."""
        return {
            "version": 1,
            "payloadType": PAYLOAD_PAGEBOOK,
            "compress": self.compress,
            "ephemeralPubKey": self.ephemeral_pub_key.hex(),
            "bookNoncePrefix": self.book_nonce_prefix.hex(),
            "wrappedBookKey": self.wrapped_book_key.hex(),
            "recipientPubKeySha256": hashlib.sha256(self.recipient_pub_bytes).hexdigest(),
        }

    def encrypt_chunk(self, index: int, raw_bytes: bytes) -> tuple[bytes, int, int]:
        """Encrypt a single chunk in RAM; returns (ct_with_tag, cipher_len, plain_len)."""
        if self._closed or self._aesgcm is None:
            raise BceError("BCE session has been closed and its key wiped from RAM")
        plain_len = len(raw_bytes)
        payload = zlib.compress(raw_bytes, level=6) if self.compress else raw_bytes
        nonce = chunk_nonce(self.book_nonce_prefix, index)
        aad = chunk_aad(index)
        ct_with_tag = self._aesgcm.encrypt(nonce, payload, aad)
        cipher_len = len(ct_with_tag) - GCM_TAG_LEN
        return ct_with_tag, cipher_len, plain_len

    def close(self) -> None:
        """Wipe in-RAM bookKey material."""
        if not self._closed:
            for i in range(len(self._book_key)):
                self._book_key[i] = 0
            self._aesgcm = None
            self._closed = True


def assemble_bce_stream(
    *,
    payload_type: int,
    flags: int,
    ephemeral_pub_key: bytes,
    book_nonce_prefix: bytes,
    wrapped_book_key: bytes,
    width: int,
    height: int,
    original_size: int,
    title: str,
    author: str,
    chunk_entries: Sequence[tuple[Path, int, int]],
) -> tuple[int, Iterator[bytes]]:
    """Prepare a streaming BCE1 assembly from encrypted chunk files on disk.

    Each item in `chunk_entries` is `(chunk_path, cipher_len, plain_len)`.
    Returns `(total_content_length, byte_iterator)`.
    """
    header = encode_header(
        payload_type=payload_type,
        flags=flags,
        ephemeral_pub_key=ephemeral_pub_key,
        book_nonce_prefix=book_nonce_prefix,
        wrapped_book_key=wrapped_book_key,
        width=width,
        height=height,
        chunk_count=len(chunk_entries),
        original_size=original_size,
        title=title,
        author=author,
    )
    directory, total_size = build_chunk_directory(
        len(header),
        [(cipher_len, plain_len) for _, cipher_len, plain_len in chunk_entries],
    )

    def _iter() -> Iterator[bytes]:
        yield header
        yield directory
        for path, cipher_len, _ in chunk_entries:
            blob = path.read_bytes()
            expected = cipher_len + GCM_TAG_LEN
            if len(blob) != expected:
                raise BceError(
                    f"Encrypted chunk {path.name} size mismatch: {len(blob)} != {expected}"
                )
            yield blob

    return total_size, _iter()


def encrypt_pagebook(
    pages: Iterable[bytes],
    recipient_pub_bytes: bytes,
    *,
    title: str = "",
    author: str = "",
    width: int = 480,
    height: int = 800,
    compress: bool = True,
    complete: bool = True,
    book_key: Optional[bytes] = None,
    book_nonce_prefix: Optional[bytes] = None,
    ephemeral_priv: Optional[ec.EllipticCurvePrivateKey] = None,
) -> bytes:
    """Encrypt an iterable of raw 1-bit pages into a complete BCE1 pagebook container."""
    session = BcePagebookSession(
        recipient_pub_bytes,
        title=title,
        author=author,
        width=width,
        height=height,
        compress=compress,
        book_key=book_key,
        book_nonce_prefix=book_nonce_prefix,
        ephemeral_priv=ephemeral_priv,
    )
    try:
        encrypted_blobs: list[bytes] = []
        chunks_meta: list[tuple[int, int]] = []
        for idx, raw_page in enumerate(pages):
            ct_with_tag, cipher_len, plain_len = session.encrypt_chunk(idx, raw_page)
            encrypted_blobs.append(ct_with_tag)
            chunks_meta.append((cipher_len, plain_len))

        flags = (FLAG_ZLIB if compress else 0) | (FLAG_COMPLETE if complete else 0)
        header = encode_header(
            payload_type=PAYLOAD_PAGEBOOK,
            flags=flags,
            ephemeral_pub_key=session.ephemeral_pub_key,
            book_nonce_prefix=session.book_nonce_prefix,
            wrapped_book_key=session.wrapped_book_key,
            width=width,
            height=height,
            chunk_count=len(encrypted_blobs),
            original_size=0,
            title=title,
            author=author,
        )
        directory, _ = build_chunk_directory(len(header), chunks_meta)
        return b"".join([header, directory, *encrypted_blobs])
    finally:
        session.close()


def encrypt_epub(
    epub_bytes: bytes,
    recipient_pub_bytes: bytes,
    *,
    title: str = "",
    author: str = "",
    chunk_size: int = DEFAULT_EPUB_CHUNK_SIZE,
    compress: bool = False,
    book_key: Optional[bytes] = None,
    book_nonce_prefix: Optional[bytes] = None,
    ephemeral_priv: Optional[ec.EllipticCurvePrivateKey] = None,
) -> bytes:
    """Encrypt an EPUB byte stream into a BCE1 container (payloadType=2)."""
    if chunk_size <= 0:
        raise BceError("chunk_size must be positive")
    load_p256_public_key(recipient_pub_bytes)
    raw_key = book_key if book_key is not None else os.urandom(BOOK_KEY_LEN)
    nonce_prefix = book_nonce_prefix if book_nonce_prefix is not None else os.urandom(NONCE_PREFIX_LEN)
    if len(raw_key) != BOOK_KEY_LEN:
        raise BceError(f"book_key must be {BOOK_KEY_LEN} bytes")
    if len(nonce_prefix) != NONCE_PREFIX_LEN:
        raise BceError(f"book_nonce_prefix must be {NONCE_PREFIX_LEN} bytes")

    ephemeral_pub_key, wrapped_book_key = wrap_book_key(
        raw_key,
        recipient_pub_bytes,
        ephemeral_priv=ephemeral_priv,
    )
    aesgcm = AESGCM(raw_key)

    encrypted_blobs: list[bytes] = []
    chunks_meta: list[tuple[int, int]] = []
    total_len = len(epub_bytes)
    idx = 0
    for pos in range(0, total_len, chunk_size):
        raw_chunk = epub_bytes[pos : pos + chunk_size]
        payload = zlib.compress(raw_chunk, level=6) if compress else raw_chunk
        ct_with_tag = aesgcm.encrypt(chunk_nonce(nonce_prefix, idx), payload, chunk_aad(idx))
        encrypted_blobs.append(ct_with_tag)
        chunks_meta.append((len(ct_with_tag) - GCM_TAG_LEN, len(raw_chunk)))
        idx += 1

    flags = (FLAG_ZLIB if compress else 0) | FLAG_COMPLETE
    header = encode_header(
        payload_type=PAYLOAD_EPUB,
        flags=flags,
        ephemeral_pub_key=ephemeral_pub_key,
        book_nonce_prefix=nonce_prefix,
        wrapped_book_key=wrapped_book_key,
        width=0,
        height=0,
        chunk_count=len(encrypted_blobs),
        original_size=total_len,
        title=title,
        author=author,
    )
    directory, _ = build_chunk_directory(len(header), chunks_meta)
    return b"".join([header, directory, *encrypted_blobs])


def decrypt_bce(data: bytes, recipient_priv: ec.EllipticCurvePrivateKey) -> BceDecrypted:
    """Decrypt and authenticate a complete BCE1 container."""
    header, entries = parse_header(data)
    book_key = unwrap_book_key(header.wrapped_book_key, header.ephemeral_pub_key, recipient_priv)
    aesgcm = AESGCM(book_key)
    compressed = bool(header.flags & FLAG_ZLIB)

    chunks: list[bytes] = []
    for idx, entry in enumerate(entries):
        blob = data[entry.file_offset : entry.file_offset + entry.cipher_len + GCM_TAG_LEN]
        try:
            plaintext = aesgcm.decrypt(
                chunk_nonce(header.book_nonce_prefix, idx),
                blob,
                chunk_aad(idx),
            )
        except InvalidTag as exc:
            raise BceError(f"Chunk {idx} authentication tag mismatch") from exc

        if compressed:
            try:
                raw_chunk = zlib.decompress(plaintext)
            except zlib.error as exc:
                raise BceError(f"Chunk {idx} zlib decompression failed: {exc}") from exc
        else:
            raw_chunk = plaintext

        if len(raw_chunk) != entry.plain_len:
            raise BceError(
                f"Chunk {idx} plainLen mismatch: got {len(raw_chunk)}, expected {entry.plain_len}"
            )
        chunks.append(raw_chunk)

    if header.payload_type == PAYLOAD_EPUB:
        actual_size = sum(len(c) for c in chunks)
        if actual_size != header.original_size:
            raise BceError(
                f"EPUB originalSize mismatch: got {actual_size}, expected {header.original_size}"
            )

    return BceDecrypted(header=header, chunks=chunks, book_key=book_key)
