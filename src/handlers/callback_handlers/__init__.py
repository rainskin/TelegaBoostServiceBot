def setup():
    from . import (
        admin_cancel_broken_order,  # noqa: F401 - registers handlers
        cancel_order,  # noqa: F401 - registers handlers
        main_menu_buttons,  # noqa: F401 - registers handlers
        navigation_buttons,  # noqa: F401 - registers handlers
        switch_currency,  # noqa: F401 - registers currency callbacks
        switch_lang,  # noqa: F401 - registers handlers
    )


setup()
