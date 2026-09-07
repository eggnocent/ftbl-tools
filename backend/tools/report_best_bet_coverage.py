"""Read-only coverage report for the active aggressive Best Bet policy."""
import argparse
import json
from backend.models.database import SessionLocal
from backend.services.best_bet_coverage_service import coverage_report


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--days',type=int,default=21)
    args=parser.parse_args()
    if not 1 <= args.days <= 365:
        parser.error('--days must be between 1 and 365')
    with SessionLocal() as db:
        print(json.dumps(coverage_report(db,days=args.days),indent=2))


if __name__=='__main__':
    main()
