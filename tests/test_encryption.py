import os
from Crypto.Cipher import AES
from Crypto.Util.Padding import pad
from audiobookdl.output.encryption import decrypt_file, remove_pkcs7_padding
from audiobookdl.utils.audiobook import AESEncryption

KEY = b"0123456789abcdef"
IV = b"fedcba9876543210"


def test_remove_pkcs7_padding():
    assert remove_pkcs7_padding(b"audio" + bytes([11]) * 11) == b"audio"
    assert remove_pkcs7_padding(b"x" * 16 + bytes([16]) * 16) == b"x" * 16


def test_keeps_data_without_valid_padding():
    assert remove_pkcs7_padding(b"") == b""
    assert remove_pkcs7_padding(b"abc\x00") == b"abc\x00"
    # Last byte looks like padding, but the bytes before it do not match
    assert remove_pkcs7_padding(b"abcd\x01\x02\x03\x03") == b"abcd\x01\x02\x03\x03"
    # Padding length larger than a block is not PKCS#7
    assert remove_pkcs7_padding(b"x" * 32 + b"\x11" * 17) == b"x" * 32 + b"\x11" * 17


def test_decrypt_file_removes_padding(tmp_path):
    plain = os.urandom(1000)
    path = tmp_path / "part.aac"
    path.write_bytes(AES.new(KEY, AES.MODE_CBC, IV).encrypt(pad(plain, AES.block_size)))
    decrypt_file(str(path), AESEncryption(KEY, IV))
    assert path.read_bytes() == plain
