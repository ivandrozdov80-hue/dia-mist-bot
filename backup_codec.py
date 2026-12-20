"""Формат зашифрованного снимка SQLite. Закрытый ключ нужен только для восстановления."""

import base64
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import re
import zlib

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

import db_backup


TAB = "DIA_MIST_Backup_v1"
HEADER = ["DIA_MIST_BACKUP_V1", "UTC", "KEY_ID", "SHA256", "CHUNKS", "PAYLOAD"]
STAMP = "%Y-%m-%dT%H:%M:%SZ"
CHUNK = 28000
MAX_CHUNKS = 64
MAX_BYTES = 64 * 1024 * 1024


def _padding():
    return padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None)


def _identifier(key):
    if not isinstance(key, rsa.RSAPublicKey) or key.key_size != 3072:
        raise ValueError("Expected RSA-3072 public key")
    der = key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return hashlib.sha256(der).hexdigest()[:16]


def public_id(public_pem):
    return _identifier(serialization.load_pem_public_key(public_pem))


def _aad(fields):
    return "|".join(fields[:3]).encode("ascii")


def encode_snapshot(path, public_pem, now):
    public = serialization.load_pem_public_key(public_pem)
    fields = ["DM1", now.astimezone(timezone.utc).strftime(STAMP), _identifier(public)]
    if Path(path).stat().st_size > MAX_BYTES:
        raise ValueError("Snapshot exceeds size limit")
    db_backup.verify_snapshot(path)
    data = zlib.compress(Path(path).read_bytes(), level=6)
    key = AESGCM.generate_key(bit_length=256)
    wrapped = public.encrypt(key, _padding())
    nonce = os.urandom(12)
    blob = wrapped + nonce + AESGCM(key).encrypt(nonce, data, _aad(fields))
    encoded = base64.b64encode(blob).decode("ascii")
    chunks = [encoded[i:i+CHUNK] for i in range(0, len(encoded), CHUNK)]
    if len(chunks) > MAX_CHUNKS:
        raise ValueError("Encoded backup exceeds sheet limit")
    return fields + [hashlib.sha256(blob).hexdigest(), str(len(chunks))] + chunks


def _unpack(row):
    if (not 6 <= len(row) <= MAX_CHUNKS + 5 or not all(isinstance(s, str) for s in row)
            or row[0] != "DM1" or not re.fullmatch(r"[a-f0-9]{16}", row[2])
            or row[4] != str(len(row) - 5)
            or not all(0 < len(s) <= CHUNK for s in row[5:])):
        raise ValueError("Invalid backup row")
    stamp = datetime.strptime(row[1], STAMP)
    if stamp.strftime(STAMP) != row[1]:
        raise ValueError("Invalid timestamp")
    data = base64.b64decode("".join(row[5:]), validate=True)
    if len(data) < 384 + 12 + 16 or hashlib.sha256(data).hexdigest() != row[3]:
        raise ValueError("Damaged backup row")
    return stamp.date(), data


def inspect_row(row):
    day, _ = _unpack(row)
    return day, row[2]


def decode_snapshot(row, private_pem):
    _, blob = _unpack(row)
    private = serialization.load_pem_private_key(private_pem, password=None)
    if _identifier(private.public_key()) != row[2]:
        raise ValueError("Wrong recovery key")
    key = private.decrypt(blob[:384], _padding())
    packed = AESGCM(key).decrypt(blob[384:396], blob[396:], _aad(row))
    reader = zlib.decompressobj()
    result = reader.decompress(packed, MAX_BYTES + 1)
    if not reader.eof or reader.unused_data or len(result) > MAX_BYTES:
        raise ValueError("Invalid compressed backup")
    return result
