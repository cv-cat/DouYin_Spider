from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from utils.private_video_decrypt import _decrypt_sample


def test_decrypt_sample_preserves_clear_subsamples():
    key = bytes.fromhex("000102030405060708090a0b0c0d0e0f")
    iv = bytes.fromhex("0011223344556677")
    protected = b"encrypted-one" + b"encrypted-two"
    decryptor = Cipher(
        algorithms.AES(key), modes.CTR(iv + b"\0" * 8)
    ).encryptor()
    encrypted = decryptor.update(protected) + decryptor.finalize()
    source = b"HEAD" + encrypted[:13] + b"KEEP" + encrypted[13:]
    expected = b"HEAD" + protected[:13] + b"KEEP" + protected[13:]

    assert _decrypt_sample(source, key, iv, [(4, 13), (4, 13)]) == expected
