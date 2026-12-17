#!/usr/bin/env python3
"""Crea (o promueve) un administrador, o le cambia la contraseña si ya existe.

Uso, desde la carpeta backend:
    .venv/bin/python create_admin.py "Sofi" sofi@jugueteria.com

Para la base de Render, usá la "External Database URL":
    DATABASE_URL='postgresql://...' .venv/bin/python create_admin.py "Sofi" sofi@jugueteria.com

Pide la contraseña sin mostrarla. Los administradores ingresan solo con
email y contraseña (sin Google Authenticator).
"""
from __future__ import annotations

import argparse
import getpass
import sys

from sqlalchemy import select

from app.database import SessionLocal
from app.models import Seller
from app.security import get_password_hash


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("name")
    parser.add_argument("email")
    args = parser.parse_args()

    password = getpass.getpass("Contraseña del admin: ")
    if len(password) < 8:
        print("La contraseña tiene que tener al menos 8 caracteres.")
        return 1
    if password != getpass.getpass("Repetila: "):
        print("Las contraseñas no coinciden.")
        return 1

    with SessionLocal() as db:
        admin = db.scalar(select(Seller).where(Seller.email == args.email))
        if admin is None:
            admin = Seller(name=args.name, email=args.email)
            db.add(admin)
        admin.name = args.name
        admin.password_hash = get_password_hash(password)
        admin.is_admin = True
        admin.active = True
        db.commit()

    print(f"\nAdmin listo: {args.name} <{args.email}>")
    print("Ya puede ingresar con su email y contraseña.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
