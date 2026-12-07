
"""Importa arquivos oficiais no PostgreSQL, com limite e processamento em lotes."""

import argparse
import hashlib
import json
import os
import sys
from collections import Counter
from pathlib import Path

try:
    from .integrity import assert_rows_consistent
    from .normalize import iter_normalized, parse_reference_month
    from .source_catalog import SOURCES
except ImportError:
    from integrity import assert_rows_consistent
    from normalize import iter_normalized, parse_reference_month
    from source_catalog import SOURCES


def file_checksum(path: Path) -> str:
    digest = hashlib.sha256()

    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)

    return digest.hexdigest()


def validate_options(
    path: Path,
    source: str,
    competence: str | None,
    batch_size: int,
    max_records: int,
) -> str | None:

    if not 1 <= batch_size <= 1000:
        raise ValueError("batch_size deve estar entre 1 e 1000")

    if max_records < 1:
        raise ValueError("max_records deve ser maior que zero")

    if source not in SOURCES:
        raise ValueError("Fonte desconhecida")

    if not path.is_file():
        raise ValueError("Arquivo nao encontrado")

    if competence is not None:
        competence = parse_reference_month(competence)

        if competence is None:
            raise ValueError("Competencia invalida")

    return competence


def scan_file(
    path: Path,
    source: str,
    competence: str | None,
    max_records: int,
    encoding: str | None = None,
    delimiter: str | None = None,
):
    """Valida o arquivo sem gravar dados no banco."""

    read = accepted = rejected = 0
    issues = Counter()
    observed_months = set()

    for item in iter_normalized(
        path,
        source,
        encoding=encoding,
        delimiter=delimiter,
    ):
        if accepted >= max_records:
            break

        read += 1
        issues.update(item.issues)

        if item.record is None:
            rejected += 1
            continue

        row = item.record
        month = row["competencia"]

        if month is not None:
            observed_months.add(month)

            if competence is not None and month != competence:
                raise ValueError(
                    "Competencia declarada diverge do arquivo"
                )

        accepted += 1

    if len(observed_months) > 1:
        raise ValueError("Arquivo contem multiplas competencias")

    final_competence = (
        competence or next(iter(observed_months), None)
    )

    return {
        "linhas_lidas": read,
        "aceitas": accepted,
        "rejeitadas": rejected,
        "competencia": final_competence,
        "ocorrencias": dict(sorted(issues.items())),
    }


def import_full(
    connection,
    path: Path,
    source: str,
    competence: str | None,
    batch_size: int = 500,
    encoding: str | None = None,
    delimiter: str | None = None,
    max_records: int = 300000,
) -> dict:

    checksum = file_checksum(path)

    read = accepted = rejected = inserted = ignored = 0
    issues = Counter()
    batch = []
    observed_months = set()

    statement = """
        INSERT INTO servidores
            (nome, cargo, orgao, uf, fonte, id_origem,
             competencia, lote_importacao_id)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (fonte, id_origem) DO NOTHING
    """

    with connection.transaction():
        with connection.cursor() as cursor:

            cursor.execute(
                """
                INSERT INTO lotes_importacao
                    (fonte, nome_arquivo, competencia, sha256)
                VALUES (%s, %s, %s, %s)
                RETURNING id
                """,
                (source, path.name, competence, checksum),
            )

            batch_id = cursor.fetchone()[0]

            def flush():
                nonlocal inserted, ignored

                if not batch:
                    return

                assert_rows_consistent(cursor, batch)

                parameters = [
                    (*row, batch_id)
                    for row in batch
                ]

                cursor.executemany(statement, parameters)

                affected = cursor.rowcount

                inserted += affected
                ignored += len(batch) - affected

                batch.clear()

            for item in iter_normalized(
                path,
                source,
                encoding=encoding,
                delimiter=delimiter,
            ):
                if accepted >= max_records:
                    break

                read += 1
                issues.update(item.issues)

                if item.record is None:
                    rejected += 1
                    continue

                row = item.record
                month = row["competencia"]

                if month is not None:
                    observed_months.add(month)

                    if competence is not None and month != competence:
                        raise ValueError(
                            "Competencia declarada diverge do arquivo"
                        )

                accepted += 1

                origin = hashlib.sha256(
                    f"{source}\0{checksum}\0{item.line_number}".encode(
                        "utf-8"
                    )
                ).hexdigest()

                batch.append((
                    row["nome"],
                    row["cargo"],
                    row["orgao"],
                    row["uf"],
                    source,
                    origin,
                    month or competence,
                ))

                if len(batch) >= batch_size:
                    flush()

            if len(observed_months) > 1:
                raise ValueError(
                    "Arquivo contem multiplas competencias"
                )

            flush()

            final_competence = (
                competence or next(iter(observed_months), None)
            )

            cursor.execute(
                """
                UPDATE lotes_importacao
                SET estado = 'concluido',
                    competencia = %s,
                    concluido_em = clock_timestamp(),
                    linhas_lidas = %s,
                    linhas_importadas = %s,
                    linhas_descartadas = %s
                WHERE id = %s
                """,
                (
                    final_competence,
                    read,
                    inserted,
                    rejected + ignored,
                    batch_id,
                ),
            )

    return {
        "fonte": source,
        "arquivo": path.name,
        "competencia": final_competence,
        "linhas_lidas": read,
        "aceitas": accepted,
        "importadas": inserted,
        "ja_existentes": ignored,
        "rejeitadas": rejected,
        "ocorrencias": dict(sorted(issues.items())),
        "lote_id": batch_id,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Importacao de arquivos oficiais com limite de registros"
    )

    parser.add_argument("--file", type=Path, required=True)
    parser.add_argument("--source", choices=sorted(SOURCES), required=True)
    parser.add_argument("--competencia")
    parser.add_argument("--batch-size", type=int, default=500)
    parser.add_argument("--max-records", type=int, default=300000)
    parser.add_argument("--encoding")
    parser.add_argument("--delimiter")
    parser.add_argument("--apply", action="store_true")

    args = parser.parse_args(argv)

    try:
        competence = validate_options(
            args.file,
            args.source,
            args.competencia,
            args.batch_size,
            args.max_records,
        )

        if not args.apply:
            report = scan_file(
                args.file,
                args.source,
                competence,
                args.max_records,
                args.encoding,
                args.delimiter,
            )

            report.update({
                "fonte": args.source,
                "arquivo": args.file.name,
                "modo": "validacao",
                "limite": args.max_records,
            })

        else:
            if not os.getenv("DATABASE_URL"):
                raise ValueError("DATABASE_URL nao configurada")

            import psycopg

            with psycopg.connect(
                os.environ["DATABASE_URL"],
                connect_timeout=10,
            ) as connection:

                report = import_full(
                    connection,
                    args.file,
                    args.source,
                    competence,
                    args.batch_size,
                    args.encoding,
                    args.delimiter,
                    args.max_records,
                )

            report["modo"] = "importacao"
            report["limite"] = args.max_records

    except Exception as error:
        print(
            f"Importacao nao concluida ({type(error).__name__}): {error}",
            file=sys.stderr,
        )
        return 2

    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
