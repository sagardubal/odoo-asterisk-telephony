from . import models
from . import controllers
from . import wizards


def post_init_hook(env):
    # Telephony on for the main company
    env["res.company"]._pbx_telephony_enable_default()
