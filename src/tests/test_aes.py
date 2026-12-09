"""拿 cryptography 当标准答案，校验纯 Python AES 实现。

跑法：python3 src/tests/test_aes.py
这个测试只在开发机上跑（cryptography 是 anaconda 自带的），
客户的包里不需要它。

重点验三件事：
  1. AES 核心（128/192/256 三个密钥长度都要过 FIPS-197 标准向量）
  2. CBC 解密和 cryptography 逐字节一致
  3. GCM 解密和 cryptography 逐字节一致
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from _aes import AES, cbc_decrypt, gcm_decrypt, strip_pkcs7  # noqa: E402


def test_fips197_vectors():
    """FIPS-197 附录 C 的官方测试向量。错了说明 AES 核心有问题。"""
    # C.1 AES-128
    key = bytes.fromhex("000102030405060708090a0b0c0d0e0f")
    plain = bytes.fromhex("00112233445566778899aabbccddeeff")
    want = bytes.fromhex("69c4e0d86a7b0430d8cdb78070b4c55a")
    aes = AES(key)
    assert aes.encrypt_block(plain) == want, f"AES-128 加密错：{aes.encrypt_block(plain).hex()}"
    assert aes.decrypt_block(want) == plain, "AES-128 解密错"

    # C.2 AES-192
    key = bytes.fromhex("000102030405060708090a0b0c0d0e0f1011121314151617")
    want = bytes.fromhex("dda97ca4864cdfe06eaf70a0ec0d7191")
    aes = AES(key)
    assert aes.encrypt_block(plain) == want, "AES-192 加密错"
    assert aes.decrypt_block(want) == plain, "AES-192 解密错"

    # C.3 AES-256
    key = bytes.fromhex("000102030405060708090a0b0c0d0e0f"
                        "101112131415161718191a1b1c1d1e1f")
    want = bytes.fromhex("8ea2b7ca516745bfeafc49904b496089")
    aes = AES(key)
    assert aes.encrypt_block(plain) == want, "AES-256 加密错"
    assert aes.decrypt_block(want) == plain, "AES-256 解密错"
    print("  ✓ FIPS-197 官方向量（128/192/256）")


def test_cbc_against_cryptography():
    """CBC 对拍。用随机密钥随机密文，跑 200 轮。"""
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    for i in range(200):
        key_len = (16, 24, 32)[i % 3]
        key = os.urandom(key_len)
        iv = os.urandom(16)
        nblocks = (i % 7) + 1
        data = os.urandom(16 * nblocks)

        enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
        ciphertext = enc.update(data) + enc.finalize()

        mine = cbc_decrypt(key, iv, ciphertext)
        assert mine == data, f"第 {i} 轮 CBC 不一致"
    print("  ✓ CBC 对拍 200 轮（16/24/32 字节密钥）")


def test_gcm_against_cryptography():
    """GCM 对拍。Windows 的 Chrome 用 AES-256-GCM。"""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    for i in range(100):
        key = os.urandom(32)
        nonce = os.urandom(12)
        data = os.urandom((i % 40) + 1)
        aad = os.urandom(i % 12)

        blob = AESGCM(key).encrypt(nonce, data, aad or None)
        ciphertext, tag = blob[:-16], blob[-16:]

        mine = gcm_decrypt(key, nonce, ciphertext, tag, aad)
        assert mine == data, f"第 {i} 轮 GCM 不一致"
    print("  ✓ GCM 对拍 100 轮（AES-256，含 AAD）")


def test_gcm_rejects_bad_tag():
    """tag 错了必须抛异常，不能悄悄返回垃圾。"""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    key, nonce = os.urandom(32), os.urandom(12)
    blob = AESGCM(key).encrypt(nonce, b"hello douyin", None)
    ciphertext, tag = blob[:-16], blob[-16:]
    bad = bytes([tag[0] ^ 0xFF]) + tag[1:]
    try:
        gcm_decrypt(key, nonce, ciphertext, bad)
    except ValueError:
        pass
    else:
        raise AssertionError("坏 tag 没被拒")
    print("  ✓ GCM 拒绝坏 tag")


def test_pkcs7():
    """填充剥离要对，也不能把非法填充搞崩。"""
    assert strip_pkcs7(b"abc" + b"\x05" * 5) == b"abc"
    assert strip_pkcs7(b"full block of 16" + b"\x10" * 16) == b"full block of 16"
    assert strip_pkcs7(b"") == b""
    # 非法填充：原样返回，不抛
    assert strip_pkcs7(b"abc\xff") == b"abc\xff"
    assert strip_pkcs7(b"abc\x00") == b"abc\x00"
    print("  ✓ PKCS7 填充（含非法输入）")


def main():
    print("AES 实现交叉验证")
    test_fips197_vectors()
    test_pkcs7()
    test_cbc_against_cryptography()
    test_gcm_against_cryptography()
    test_gcm_rejects_bad_tag()
    print("\n全部通过")


if __name__ == "__main__":
    main()
