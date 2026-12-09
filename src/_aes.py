"""纯 Python 的 AES，只用来解浏览器 cookie。

为什么不引 cryptography：交付给客户的包不想再多 10MB 原生库，
而且 cookie 解密的数据量极小（几十条、每条不到 200 字节），
纯 Python 完全够用。这个模块上线前用 cryptography 交叉验证过
（见 src/tests/test_aes.py），逐字节一致。

只实现解密需要的两个模式：
  - CBC   macOS 上的 Chrome / Edge / Brave 用 AES-128-CBC
  - GCM   Windows 上的 Chrome 80+ 用 AES-256-GCM
"""

SBOX = bytes.fromhex(
    "637c777bf26b6fc53001672bfed7ab76ca82c97dfa5947f0add4a2af9ca472c0"
    "b7fd9326363ff7cc34a5e5f171d8311504c723c31896059a071280e2eb27b275"
    "09832c1a1b6e5aa0523bd6b329e32f8453d100ed20fcb15b6acbbe394a4c58cf"
    "d0efaafb434d338545f9027f503c9fa851a3408f929d38f5bcb6da2110fff3d2"
    "cd0c13ec5f974417c4a77e3d645d197360814fdc222a908846eeb814de5e0bdb"
    "e0323a0a4906245cc2d3ac629195e479e7c8376d8dd54ea96c56f4ea657aae08"
    "ba78252e1ca6b4c6e8dd741f4bbd8b8a703eb5664803f60e613557b986c11d9e"
    "e1f8981169d98e949b1e87e9ce5528df8ca1890dbfe6426841992d0fb054bb16"
)

# 逆 S 盒由正 S 盒反推，省去抄一份容易出错的大表
INV_SBOX = bytearray(256)
for _i, _v in enumerate(SBOX):
    INV_SBOX[_v] = _i
INV_SBOX = bytes(INV_SBOX)

RCON = (0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36, 0x6C, 0xD8)


def _xtime(a):
    a <<= 1
    if a & 0x100:
        a = (a ^ 0x11B) & 0xFF
    return a


def _gmul(a, b):
    """GF(2^8) 乘法，用于 MixColumns。"""
    r = 0
    for _ in range(8):
        if b & 1:
            r ^= a
        b >>= 1
        a = _xtime(a)
    return r


# 预计算 MixColumns 用到的乘法表，解密时快一些
_MUL2 = [_gmul(i, 2) for i in range(256)]
_MUL3 = [_gmul(i, 3) for i in range(256)]
_MUL9 = [_gmul(i, 9) for i in range(256)]
_MUL11 = [_gmul(i, 11) for i in range(256)]
_MUL13 = [_gmul(i, 13) for i in range(256)]
_MUL14 = [_gmul(i, 14) for i in range(256)]


class AES:
    """AES 分组密码。nrounds 由密钥长度决定：128→10, 192→12, 256→14。"""

    def __init__(self, key: bytes):
        if len(key) not in (16, 24, 32):
            raise ValueError(f"AES 密钥长度必须是 16/24/32，收到 {len(key)}")
        self.nk = len(key) // 4
        self.nrounds = self.nk + 6
        self.round_keys = self._expand(key)

    def _expand(self, key: bytes):
        """密钥扩展。返回每个轮密钥的 16 字节。"""
        nk, nr = self.nk, self.nrounds
        w = [list(key[4 * i:4 * i + 4]) for i in range(nk)]

        for i in range(nk, 4 * (nr + 1)):
            temp = list(w[i - 1])
            if i % nk == 0:
                temp = temp[1:] + temp[:1]                     # RotWord
                temp = [SBOX[b] for b in temp]                 # SubWord
                temp[0] ^= RCON[i // nk - 1]
            elif nk > 6 and i % nk == 4:
                temp = [SBOX[b] for b in temp]                 # 只有 AES-256 有这步
            w.append([w[i - nk][j] ^ temp[j] for j in range(4)])

        return [bytes(sum(w[4 * r:4 * r + 4], [])) for r in range(nr + 1)]

    def encrypt_block(self, block: bytes) -> bytes:
        s = self._add_round_key(list(block), 0)
        for r in range(1, self.nrounds):
            s = [SBOX[b] for b in s]
            s = self._shift_rows(s)
            s = self._mix_columns(s)
            s = self._add_round_key(s, r)
        s = [SBOX[b] for b in s]
        s = self._shift_rows(s)
        return bytes(self._add_round_key(s, self.nrounds))

    def decrypt_block(self, block: bytes) -> bytes:
        s = self._add_round_key(list(block), self.nrounds)
        for r in range(self.nrounds - 1, 0, -1):
            s = self._inv_shift_rows(s)
            s = [INV_SBOX[b] for b in s]
            s = self._add_round_key(s, r)
            s = self._inv_mix_columns(s)
        s = self._inv_shift_rows(s)
        s = [INV_SBOX[b] for b in s]
        return bytes(self._add_round_key(s, 0))

    # ---- 轮内变换。状态按列优先：s[4*c + r] ----

    def _add_round_key(self, s, r):
        k = self.round_keys[r]
        return [s[i] ^ k[i] for i in range(16)]

    @staticmethod
    def _shift_rows(s):
        return [
            s[0],  s[5],  s[10], s[15],
            s[4],  s[9],  s[14], s[3],
            s[8],  s[13], s[2],  s[7],
            s[12], s[1],  s[6],  s[11],
        ]

    @staticmethod
    def _inv_shift_rows(s):
        return [
            s[0],  s[13], s[10], s[7],
            s[4],  s[1],  s[14], s[11],
            s[8],  s[5],  s[2],  s[15],
            s[12], s[9],  s[6],  s[3],
        ]

    @staticmethod
    def _mix_columns(s):
        out = [0] * 16
        for c in range(4):
            i = 4 * c
            a0, a1, a2, a3 = s[i], s[i + 1], s[i + 2], s[i + 3]
            out[i]     = _MUL2[a0] ^ _MUL3[a1] ^ a2 ^ a3
            out[i + 1] = a0 ^ _MUL2[a1] ^ _MUL3[a2] ^ a3
            out[i + 2] = a0 ^ a1 ^ _MUL2[a2] ^ _MUL3[a3]
            out[i + 3] = _MUL3[a0] ^ a1 ^ a2 ^ _MUL2[a3]
        return out

    @staticmethod
    def _inv_mix_columns(s):
        out = [0] * 16
        for c in range(4):
            i = 4 * c
            a0, a1, a2, a3 = s[i], s[i + 1], s[i + 2], s[i + 3]
            out[i]     = _MUL14[a0] ^ _MUL11[a1] ^ _MUL13[a2] ^ _MUL9[a3]
            out[i + 1] = _MUL9[a0] ^ _MUL14[a1] ^ _MUL11[a2] ^ _MUL13[a3]
            out[i + 2] = _MUL13[a0] ^ _MUL9[a1] ^ _MUL14[a2] ^ _MUL11[a3]
            out[i + 3] = _MUL11[a0] ^ _MUL13[a1] ^ _MUL9[a2] ^ _MUL14[a3]
        return out


def cbc_decrypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    """CBC 解密。data 必须是 16 的整数倍。不去 padding，交给调用方。"""
    if len(data) % 16:
        raise ValueError(f"CBC 密文长度必须是 16 的倍数，收到 {len(data)}")
    aes = AES(key)
    out = bytearray()
    prev = iv
    for i in range(0, len(data), 16):
        block = data[i:i + 16]
        plain = aes.decrypt_block(block)
        out += bytes(p ^ q for p, q in zip(plain, prev))
        prev = block
    return bytes(out)


def strip_pkcs7(data: bytes) -> bytes:
    """去 PKCS7 填充。填充非法就原样返回 —— 浏览器偶有脏数据。"""
    if not data:
        return data
    pad = data[-1]
    if 1 <= pad <= 16 and len(data) >= pad and data[-pad:] == bytes([pad]) * pad:
        return data[:-pad]
    return data


# ---------------- GCM（Windows 的 Chrome 80+ 用这个） ----------------

def _ghash_mul(x: int, y: int) -> int:
    """GF(2^128) 乘法，按 GCM 的位序约定。"""
    z = 0
    v = y
    for i in range(128):
        if (x >> (127 - i)) & 1:
            z ^= v
        if v & 1:
            v = (v >> 1) ^ 0xE1000000000000000000000000000000
        else:
            v >>= 1
    return z


def _ghash(h: int, data: bytes) -> int:
    y = 0
    for i in range(0, len(data), 16):
        block = data[i:i + 16]
        if len(block) < 16:
            block = block + b"\x00" * (16 - len(block))
        y = _ghash_mul(y ^ int.from_bytes(block, "big"), h)
    return y


def _ctr_keystream(aes: AES, nonce: bytes, length: int, start: int = 1) -> bytes:
    """GCM 的计数器模式：96 位 nonce + 32 位计数。

    start=1 得到 E(K, J0)，用来算 tag；
    加密/解密正文要从 2 开始，因为 J0 已经被 tag 用掉了。
    """
    out = bytearray()
    counter = start
    while len(out) < length:
        block = nonce + counter.to_bytes(4, "big")
        out += aes.encrypt_block(block)
        counter += 1
    return bytes(out[:length])


def gcm_decrypt(key: bytes, nonce: bytes, ciphertext: bytes, tag: bytes,
                aad: bytes = b"") -> bytes:
    """AES-GCM 解密并校验 tag。tag 不对就抛 ValueError。"""
    aes = AES(key)
    h = int.from_bytes(aes.encrypt_block(b"\x00" * 16), "big")

    # GHASH 的输入：AAD || 填充 || 密文 || 填充 || 长度块
    def pad16(b):
        return b + b"\x00" * (-len(b) % 16)

    lengths = (len(aad) * 8).to_bytes(8, "big") + (len(ciphertext) * 8).to_bytes(8, "big")
    s = _ghash(h, pad16(aad) + pad16(ciphertext) + lengths)

    expected = _ctr_keystream(aes, nonce, 16)
    expected = bytes(a ^ b for a, b in zip(expected, s.to_bytes(16, "big")))
    if expected != tag:
        raise ValueError("GCM tag 校验失败，密钥不对或数据损坏")

    return bytes(a ^ b for a, b in zip(
        ciphertext, _ctr_keystream(aes, nonce, len(ciphertext), start=2)))
