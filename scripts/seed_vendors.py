import argparse

from sqlalchemy import Connection, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError

from app.db import get_engine
from app.models import Vendor
from scripts.vendor_master import load_vendors, normalize_name


def seed_vendors(connection: Connection, expected_db: str) -> int:
    actual_db = connection.scalar(text("SELECT current_database()"))
    if actual_db != expected_db:
        raise ValueError(f"Expected database {expected_db!r}, connected to {actual_db!r}")

    rows = [
        dict(vendor, normalized_name=normalize_name(vendor["canonical_name"]))
        for vendor in load_vendors()
    ]
    statement = insert(Vendor).values(rows).on_conflict_do_nothing(index_elements=[Vendor.vendor_code])
    return len(connection.execute(statement.returning(Vendor.id)).scalars().all())


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed the eight fictional vendor definitions.")
    parser.add_argument("--expected-db", required=True)
    args = parser.parse_args()
    try:
        with get_engine().begin() as connection:
            inserted = seed_vendors(connection, args.expected_db)
    except ValueError as error:
        parser.exit(1, f"Vendor seed failed: {error}\n")
    except SQLAlchemyError:
        parser.exit(1, "Vendor seed failed: check the database connection and Alembic revision.\n")
    print(f"Inserted {inserted} fictional vendors into {args.expected_db}.")


if __name__ == "__main__":
    main()
