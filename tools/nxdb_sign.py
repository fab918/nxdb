#!/usr/bin/env python3
"""Ed25519 signature of the NXDB manifest (RFC 8032), in plain Python: CI needs no package.

    nxdb_sign.py keygen KEYFILE        writes a new private key (hex seed) and prints the public key for NXEmu
    nxdb_sign.py sign MANIFEST         signs with the key in $NXDB_SIGNING_KEY (hex seed), writes MANIFEST.sig
    nxdb_sign.py verify MANIFEST PUB   checks MANIFEST.sig against a public key (hex)

NXEmu refuses a manifest without a valid signature; the manifest holds the SHA-256 of everything else.
"""
import hashlib
import os
import secrets
import sys
from pathlib import Path

P = 2 ** 255 - 19
L = 2 ** 252 + 27742317777372353535851937790883648493
D = -121665 * pow(121666, P - 2, P) % P
SQRT_M1 = pow(2, (P - 1) // 4, P)


def sha512(data):
    return hashlib.sha512(data).digest()


def recover_x(y, sign):
    xx = (y * y - 1) * pow(D * y * y + 1, P - 2, P) % P
    x = pow(xx, (P + 3) // 8, P)
    if (x * x - xx) % P:
        x = x * SQRT_M1 % P
    if (x * x - xx) % P:
        return None
    if x & 1 != sign:
        x = P - x
    return x


BY = 4 * pow(5, P - 2, P) % P
BX = recover_x(BY, 0)
BASE = (BX, BY, 1, BX * BY % P)
ZERO = (0, 1, 1, 0)


def add(p, q):
    a = (p[1] - p[0]) * (q[1] - q[0]) % P
    b = (p[1] + p[0]) * (q[1] + q[0]) % P
    c = 2 * p[3] * q[3] * D % P
    d = 2 * p[2] * q[2] % P
    e, f, g, h = b - a, d - c, d + c, b + a
    return (e * f % P, g * h % P, f * g % P, e * h % P)


def mul(s, p):
    q = ZERO
    while s:
        if s & 1:
            q = add(q, p)
        p = add(p, p)
        s >>= 1
    return q


def encode(p):
    zi = pow(p[2], P - 2, P)
    x, y = p[0] * zi % P, p[1] * zi % P
    return (y | (x & 1) << 255).to_bytes(32, 'little')


def decode(data):
    y = int.from_bytes(data, 'little')
    sign, y = y >> 255, y & ((1 << 255) - 1)
    x = recover_x(y, sign) if y < P else None
    return None if x is None else (x, y, 1, x * y % P)


def equal(p, q):
    return (p[0] * q[2] - q[0] * p[2]) % P == 0 and (p[1] * q[2] - q[1] * p[2]) % P == 0


def expand(seed):
    h = sha512(seed)
    a = int.from_bytes(h[:32], 'little')
    a &= (1 << 254) - 8
    a |= 1 << 254
    return a, h[32:]


def public_key(seed):
    return encode(mul(expand(seed)[0], BASE))


def sign(seed, message):
    a, prefix = expand(seed)
    public = encode(mul(a, BASE))
    r = int.from_bytes(sha512(prefix + message), 'little') % L
    big_r = encode(mul(r, BASE))
    k = int.from_bytes(sha512(big_r + public + message), 'little') % L
    return big_r + ((r + k * a) % L).to_bytes(32, 'little')


def verify(public, message, signature):
    a, r = decode(public), decode(signature[:32])
    s = int.from_bytes(signature[32:], 'little')
    if a is None or r is None or s >= L:
        return False
    k = int.from_bytes(sha512(signature[:32] + public + message), 'little') % L
    return equal(mul(s, BASE), add(r, mul(k, a)))


def self_test():
    # RFC 8032, 7.1, test 1
    seed = bytes.fromhex('9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60')
    assert public_key(seed).hex() == 'd75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a'
    assert sign(seed, b'').hex() == ('e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bac'
                                     'c61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b')
    assert verify(public_key(seed), b'', sign(seed, b'')) and not verify(public_key(seed), b'x', sign(seed, b''))


def main():
    self_test()
    if len(sys.argv) == 3 and sys.argv[1] == 'keygen':
        key = Path(sys.argv[2])
        if key.exists():
            sys.exit(f'{key} exists: not replacing a key')
        seed = secrets.token_bytes(32)
        key.write_text(seed.hex() + '\n', encoding='ascii')
        print(f'private key: {key} (keep it offline; put it in the NXDB_SIGNING_KEY secret)')
        print(f'public key for NXEmu: {public_key(seed).hex()}')
    elif len(sys.argv) == 3 and sys.argv[1] == 'sign':
        seed = bytes.fromhex(os.environ.get('NXDB_SIGNING_KEY', '').strip())
        if len(seed) != 32:
            sys.exit('NXDB_SIGNING_KEY must hold the 32-byte private key in hex')
        manifest = Path(sys.argv[2])
        signature = sign(seed, manifest.read_bytes())
        Path(str(manifest) + '.sig').write_text(signature.hex() + '\n', encoding='ascii')
        print(f'signed {manifest} with {public_key(seed).hex()}')
    elif len(sys.argv) == 4 and sys.argv[1] == 'verify':
        manifest = Path(sys.argv[2])
        signature = bytes.fromhex(Path(str(manifest) + '.sig').read_text(encoding='ascii').strip())
        if not verify(bytes.fromhex(sys.argv[3]), manifest.read_bytes(), signature):
            sys.exit('bad signature')
        print('signature ok')
    else:
        sys.exit(__doc__)


if __name__ == '__main__':
    main()
