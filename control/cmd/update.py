"""factory update [<org>]"""

from control import service, update

help = "run this program as the service, and put the previous copy back when it is not healthy ([<org>])"


def run(args):
    return service.command("update", lambda org, o: update.run(org), args)
