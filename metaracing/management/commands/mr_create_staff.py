"""Create or reset a MetaRacing admin login (not a Django admin user).

    python manage.py mr_create_staff <username> [--name "Front Desk"]

Prompts for the password so it never lands in shell history.
"""

import getpass

from django.core.management.base import BaseCommand, CommandError

from metaracing.models import StaffAccount


class Command(BaseCommand):
    help = "Create or reset a MetaRacing staff (admin) account"

    def add_arguments(self, parser):
        parser.add_argument("username")
        parser.add_argument("--name", default="", help="Display name")
        parser.add_argument("--deactivate", action="store_true", help="Disable this account instead")

    def handle(self, *args, username, name, deactivate, **opts):
        staff = StaffAccount.objects.filter(username__iexact=username).first()
        if deactivate:
            if not staff:
                raise CommandError(f"No staff account {username!r}")
            staff.is_active = False
            staff.save(update_fields=["is_active"])
            self.stdout.write(self.style.SUCCESS(f"Deactivated {staff.username}"))
            return

        password = getpass.getpass("Password: ")
        if len(password) < 10:
            raise CommandError("Use at least 10 characters")
        if password != getpass.getpass("Password again: "):
            raise CommandError("Passwords do not match")

        created = staff is None
        staff = staff or StaffAccount(username=username)
        if name:
            staff.display_name = name
        staff.is_active = True
        staff.set_password(password)
        staff.save()
        verb = "Created" if created else "Reset password for"
        self.stdout.write(self.style.SUCCESS(f"{verb} MetaRacing staff account {staff.username}"))
