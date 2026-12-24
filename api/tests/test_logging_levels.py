import logging


def test_outgoing_request_lines_stay_out_of_the_log():
    # The host drops messages past 500 a second, and one refresh passed that.
    import app.main

    app.main.create_app()
    assert logging.getLogger("httpx").getEffectiveLevel() == logging.WARNING
