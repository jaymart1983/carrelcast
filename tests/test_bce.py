import hashlib
import struct
import zlib
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from bridge import bce


# Deterministic P-256 scalars for reproducible golden test vectors (never use in production).
GOLDEN_RECIPIENT_PRIV_HEX = (
    "1111111111111111111111111111111111111111111111111111111111111111"
)
GOLDEN_EPHEMERAL_PRIV_HEX = (
    "2222222222222222222222222222222222222222222222222222222222222222"
)
GOLDEN_BOOK_KEY_HEX = (
    "000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f"
)
GOLDEN_NONCE_PREFIX_HEX = "a1b2c3d4e5f60708"


def test_bce1_exact_binary_layout_and_independent_reference_verification():
    recipient_priv = bce.private_key_from_raw_bytes(bytes.fromhex(GOLDEN_RECIPIENT_PRIV_HEX))
    recipient_pub = bce.export_p256_public_key(recipient_priv.public_key())
    ephemeral_priv = bce.private_key_from_raw_bytes(bytes.fromhex(GOLDEN_EPHEMERAL_PRIV_HEX))
    ephemeral_pub = bce.export_p256_public_key(ephemeral_priv.public_key())
    book_key = bytes.fromhex(GOLDEN_BOOK_KEY_HEX)
    nonce_prefix = bytes.fromhex(GOLDEN_NONCE_PREFIX_HEX)

    page0 = bytes([0xFF] * 24000 + [0xAA] * 24000)  # 48,000 bytes (480x800 1-bit)
    page1 = bytes([0x55] * 48000)
    title = "Dune"
    author = "Frank Herbert"

    blob = bce.encrypt_pagebook(
        [page0, page1],
        recipient_pub,
        title=title,
        author=author,
        width=480,
        height=800,
        compress=True,
        complete=True,
        book_key=book_key,
        book_nonce_prefix=nonce_prefix,
        ephemeral_priv=ephemeral_priv,
    )

    # Verify exact byte offsets in header per BCE1 spec.
    assert blob[0:4] == b"BCE1"
    title_b = title.encode("utf-8")
    author_b = author.encode("utf-8")
    expected_header_len = 149 + len(title_b) + len(author_b)
    assert struct.unpack_from("<H", blob, 4)[0] == expected_header_len
    assert blob[6] == 1  # payloadType = pagebook
    assert blob[7] == 0x03  # FLAG_ZLIB | FLAG_COMPLETE
    assert blob[8:73] == ephemeral_pub
    assert blob[73:81] == nonce_prefix

    # Independently recompute key wrap from scratch.
    shared_x = ephemeral_priv.exchange(ec.ECDH(), recipient_priv.public_key())
    assert len(shared_x) == 32
    kdf_in = b"BCE1|WRAP|" + shared_x + ephemeral_pub + recipient_pub
    assert len(kdf_in) == 172
    expected_wrap_key = hashlib.sha256(kdf_in).digest()
    expected_wrapped_key = AESGCM(expected_wrap_key).encrypt(b"\x00" * 12, book_key, b"BCE1|KEY")
    assert len(expected_wrapped_key) == 48
    assert blob[81:129] == expected_wrapped_key

    assert struct.unpack_from("<H", blob, 129)[0] == 480
    assert struct.unpack_from("<H", blob, 131)[0] == 800
    assert struct.unpack_from("<I", blob, 133)[0] == 2
    assert struct.unpack_from("<Q", blob, 137)[0] == 0
    assert struct.unpack_from("<H", blob, 145)[0] == len(title_b)
    assert blob[147 : 147 + len(title_b)] == title_b
    author_len_off = 147 + len(title_b)
    assert struct.unpack_from("<H", blob, author_len_off)[0] == len(author_b)
    assert blob[author_len_off + 2 : expected_header_len] == author_b

    # Verify chunk directory at headerLen (2 * 16 = 32 bytes).
    dir_start = expected_header_len
    off0, clen0, plen0 = struct.unpack_from("<QII", blob, dir_start)
    off1, clen1, plen1 = struct.unpack_from("<QII", blob, dir_start + 16)
    assert off0 == dir_start + 32
    assert plen0 == 48000
    assert off1 == off0 + clen0 + 16
    assert plen1 == 48000
    assert off1 + clen1 + 16 == len(blob)

    # Independently decrypt chunk 0 & chunk 1 using raw AESGCM.
    pt0 = AESGCM(book_key).decrypt(
        nonce_prefix + struct.pack("<I", 0),
        blob[off0 : off0 + clen0 + 16],
        b"BCE1|CHUNK|" + struct.pack("<I", 0),
    )
    assert zlib.decompress(pt0) == page0

    pt1 = AESGCM(book_key).decrypt(
        nonce_prefix + struct.pack("<I", 1),
        blob[off1 : off1 + clen1 + 16],
        b"BCE1|CHUNK|" + struct.pack("<I", 1),
    )
    assert zlib.decompress(pt1) == page1

    # Roundtrip via decrypt_bce().
    decrypted = bce.decrypt_bce(blob, recipient_priv)
    assert decrypted.header.payload_type == bce.PAYLOAD_PAGEBOOK
    assert decrypted.header.title == title
    assert decrypted.header.author == author
    assert decrypted.header.width == 480
    assert decrypted.header.height == 800
    assert decrypted.book_key == book_key
    assert decrypted.chunks == [page0, page1]


def test_bce1_pagebook_uncompressed_roundtrip():
    priv, pub = bce.generate_p256_keypair()
    page = bytes(range(256)) * 187 + bytes(128)  # 48,000 bytes
    assert len(page) == 48000

    blob = bce.encrypt_pagebook(
        [page],
        pub,
        title="Raw Test",
        author="Tester",
        compress=False,
        complete=True,
    )
    decrypted = bce.decrypt_bce(blob, priv)
    assert decrypted.header.flags == bce.FLAG_COMPLETE
    assert decrypted.chunks == [page]


def test_bce1_epub_multichunk_roundtrip():
    priv, pub = bce.generate_p256_keypair()
    # Multi-chunk payload > 2 * 64 KiB
    epub_data = b"PK\x03\x04" + (b"Bluecarrel-EPUB-test-data-0123456789" * 4500)
    assert len(epub_data) > 131072

    blob = bce.encrypt_epub(epub_data, pub, title="The Left Hand of Darkness", author="Ursula K. Le Guin")
    decrypted = bce.decrypt_bce(blob, priv)

    assert decrypted.header.payload_type == bce.PAYLOAD_EPUB
    assert decrypted.header.width == 0
    assert decrypted.header.height == 0
    assert decrypted.header.original_size == len(epub_data)
    assert decrypted.header.chunk_count == (len(epub_data) + 65535) // 65536
    assert decrypted.epub_bytes == epub_data


def test_bce1_utf8_title_author_truncation():
    priv, pub = bce.generate_p256_keypair()
    # 3-byte UTF-8 characters so naive byte slicing at 256 would corrupt UTF-8.
    long_title = "\u672c" * 120  # 360 UTF-8 bytes
    long_author = "A" * 300

    blob = bce.encrypt_pagebook([b"\xff" * 60], pub, title=long_title, author=long_author, width=8, height=60)
    decrypted = bce.decrypt_bce(blob, priv)
    assert len(decrypted.header.title.encode("utf-8")) <= 256
    assert len(decrypted.header.author.encode("utf-8")) <= 256
    assert decrypted.header.title == "\u672c" * 85  # 85 * 3 = 255 bytes


def test_bce1_tamper_and_wrong_key_rejected():
    priv, pub = bce.generate_p256_keypair()
    wrong_priv, _ = bce.generate_p256_keypair()
    blob = bce.encrypt_pagebook([b"\xff" * 48000, b"\x00" * 48000], pub, title="Secret")

    # Wrong recipient key
    with pytest.raises(bce.BceError, match="authentication tag"):
        bce.decrypt_bce(blob, wrong_priv)

    # Flip bit in wrappedBookKey
    tampered_key = bytearray(blob)
    tampered_key[90] ^= 0x01
    with pytest.raises(bce.BceError, match="authentication tag"):
        bce.decrypt_bce(bytes(tampered_key), priv)

    # Flip bit in last byte (chunk 1 GCM tag)
    tampered_chunk = bytearray(blob)
    tampered_chunk[-1] ^= 0x80
    with pytest.raises(bce.BceError, match="Chunk 1 authentication tag"):
        bce.decrypt_bce(bytes(tampered_chunk), priv)

    # Swap chunk 0 and chunk 1 payloads (must fail because index is bound in nonce + AAD)
    header, entries = bce.parse_header(blob)
    p0 = bytes([0xAA] * 100)
    p1 = bytes([0xBB] * 100)
    same_len_blob = bce.encrypt_pagebook([p0, p1], pub, compress=False)
    _, same_entries = bce.parse_header(same_len_blob)
    swapped = bytearray(same_len_blob)
    c0_slice = slice(same_entries[0].file_offset, same_entries[0].file_offset + same_entries[0].cipher_len + 16)
    c1_slice = slice(same_entries[1].file_offset, same_entries[1].file_offset + same_entries[1].cipher_len + 16)
    swapped[c0_slice], swapped[c1_slice] = same_len_blob[c1_slice], same_len_blob[c0_slice]
    with pytest.raises(bce.BceError, match="Chunk 0 authentication tag"):
        bce.decrypt_bce(bytes(swapped), priv)


def test_bce_session_stream_assembly_and_close(tmp_path: Path):
    priv, pub = bce.generate_p256_keypair()
    pages = [bytes([0xFF] * 48000), bytes([0xF0] * 48000)]

    session = bce.BcePagebookSession(pub, title="Streamed", author="CarrelCast", width=480, height=800)
    chunk_entries = []
    for idx, raw in enumerate(pages):
        ct, clen, plen = session.encrypt_chunk(idx, raw)
        p = tmp_path / f"page_{idx:06d}.bcechunk"
        p.write_bytes(ct)
        chunk_entries.append((p, clen, plen))

    meta = session.public_metadata()
    session.close()

    with pytest.raises(bce.BceError, match="closed"):
        session.encrypt_chunk(2, pages[0])

    total_size, stream_iter = bce.assemble_bce_stream(
        payload_type=bce.PAYLOAD_PAGEBOOK,
        flags=bce.FLAG_ZLIB | bce.FLAG_COMPLETE,
        ephemeral_pub_key=bytes.fromhex(str(meta["ephemeralPubKey"])),
        book_nonce_prefix=bytes.fromhex(str(meta["bookNoncePrefix"])),
        wrapped_book_key=bytes.fromhex(str(meta["wrappedBookKey"])),
        width=480,
        height=800,
        original_size=0,
        title="Streamed",
        author="CarrelCast",
        chunk_entries=chunk_entries,
    )
    assembled = b"".join(stream_iter)
    assert len(assembled) == total_size

    decrypted = bce.decrypt_bce(assembled, priv)
    assert decrypted.chunks == pages
    assert decrypted.header.title == "Streamed"
    assert decrypted.header.author == "CarrelCast"
