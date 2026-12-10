"""Interactively create the first TalkBee super admin."""
import getpass
import uuid

from sqlalchemy import select

from app.core.database import SessionLocal
from app.models.admin_user import AdminUser
from app.api.routes.admin import _hash_password


def main():
    email = input("Admin email: ").strip().lower()
    name = input("Admin name: ").strip()
    password = getpass.getpass("Password: ")
    if len(password) < 8:
        raise SystemExit("Password must contain at least 8 characters")
    with SessionLocal() as db:
        if db.scalar(select(AdminUser.id)):
            raise SystemExit("An admin already exists; refusing first-admin seed")
        db.add(AdminUser(id=uuid.uuid4(), email=email, name=name,
            hashed_password=_hash_password(password), role="super_admin", is_active=True))
        db.commit()
    print(f"Created super_admin {email}")


if __name__ == "__main__":
    main()
