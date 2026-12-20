"""Восстановление из CSV вкладки DIA_MIST_Backup_v1 в новый файл SQLite."""

import argparse
import csv
from datetime import date
import os
from pathlib import Path
import sys
import tempfile

from cryptography.hazmat.primitives import serialization

import backup_codec as codec
import db_backup


class RestoreError(ValueError):
    pass


def _trim(row):
    while row and not row[-1]:
        row.pop()
    return row


def _select(source, key_id, day):
    selected = None
    with source.open(encoding="utf-8-sig", newline="") as stream:
        rows = csv.reader(stream, strict=True)
        if _trim(next(rows, [])) != codec.HEADER:
            raise RestoreError(f"Нужен CSV вкладки {codec.TAB}.")
        for row in rows:
            if not _trim(row):
                continue
            if day and (len(row) < 2 or row[1][:10] != day.isoformat()):
                continue
            try:
                _, identifier = codec.inspect_row(row)
            except ValueError:
                raise RestoreError(f"Повреждена строка {rows.line_num}. Выберите другую дату через --day.") from None
            if identifier == key_id and (selected is None or row[1] > selected[1]):
                selected = row
    if selected is None:
        raise RestoreError("Нет снимка для этого ключа и выбранного периода.")
    return selected


def restore(source, key, output, day=None):
    if any(os.path.lexists(str(output) + ext) for ext in ("", "-wal", "-shm", "-journal")):
        raise FileExistsError
    pem = key.read_bytes()
    private = serialization.load_pem_private_key(pem, password=None)
    public = private.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    row = _select(source, codec.public_id(public), day)
    data = codec.decode_snapshot(row, pem)
    file = tempfile.NamedTemporaryFile(dir=output.parent, delete=False)
    snapshot = Path(file.name)
    try:
        with file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        db_backup.verify_snapshot(snapshot)
        # Публикуем проверенный файл только при свободном имени.
        os.link(snapshot, output)
    finally:
        snapshot.unlink(missing_ok=True)
    return row[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv", type=Path)
    parser.add_argument("--key", type=Path, required=True, help="Закрытый ключ PEM")
    parser.add_argument("--output", type=Path, required=True, help="Новый файл SQLite")
    parser.add_argument("--day", type=date.fromisoformat, metavar="YYYY-MM-DD", help="Дата по UTC")
    args = parser.parse_args()
    try:
        stamp = restore(args.csv, args.key, args.output, args.day)
    except RestoreError as exc:
        print(exc, file=sys.stderr)
    except FileExistsError:
        print("Файл базы или её журнал уже существует. Выберите другое имя.", file=sys.stderr)
    except OSError:
        print("Не удалось прочитать или сохранить файлы. Проверьте пути и права доступа.", file=sys.stderr)
    except Exception:
        print("Проверка копии не прошла. Проверьте ключ и целостность CSV.", file=sys.stderr)
    else:
        print(f"База восстановлена и проверена. Снимок от {stamp}.")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
