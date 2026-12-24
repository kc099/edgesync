"""Register a rig, or rotate its key, and print the API key once.

    python manage.py mr_create_rig rig-1 "3 Screen Monitor Rig 1"
    python manage.py mr_create_rig rig-1 --rotate
"""

from django.core.management.base import BaseCommand, CommandError

from metaracing.models import Rig


class Command(BaseCommand):
    help = "Create a MetaRacing rig (or rotate its key) and print its X-Rig-Key"

    def add_arguments(self, parser):
        parser.add_argument("code")
        parser.add_argument("name", nargs="?", default="")
        parser.add_argument("--rotate", action="store_true", help="Replace the key of an existing rig")

    def handle(self, *args, code, name, rotate, **opts):
        rig = Rig.objects.filter(code=code).first()
        if rig and not rotate:
            raise CommandError(f"Rig {code!r} exists. Use --rotate to issue a new key.")
        if not rig and rotate:
            raise CommandError(f"No rig {code!r} to rotate")
        if not rig:
            if not name:
                raise CommandError("Give a display name for a new rig")
            rig = Rig(code=code, name=name)
        elif name:
            rig.name = name
        key = rig.set_new_key()
        rig.save()
        self.stdout.write(self.style.SUCCESS(f"Rig {rig.code} ready. Store this key on the rig; it is not shown again:"))
        self.stdout.write(key)
