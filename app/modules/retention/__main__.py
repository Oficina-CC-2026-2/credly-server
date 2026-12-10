"""Execução manual da retenção:  python -m app.modules.retention [--dry-run | --execute]

Sem opção, usa CREDLY_RETENTION_DRY_RUN. Com CREDLY_RETENTION_ENABLED falso nada acontece.
Imprime só contagens e ids de registros, nunca dado pessoal.
"""
import argparse
import json
import sys

from app.modules.retention.worker import purge_expired_data


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", dest="dry_run", action="store_true", default=None,
                      help="só relata o que venceu")
    mode.add_argument("--execute", dest="dry_run", action="store_false",
                      help="anonimiza e apaga de verdade (exige CREDLY_RETENTION_ENABLED=true)")
    args = parser.parse_args(argv)
    report = purge_expired_data(dry_run=args.dry_run)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
