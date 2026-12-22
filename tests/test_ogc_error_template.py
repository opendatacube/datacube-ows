# This file is part of datacube-ows, part of the Open Data Cube project.
# See https://opendatacube.org for more information.
#
# Copyright (c) 2017-2024 OWS Contributors
# SPDX-License-Identifier: Apache-2.0

import os
import traceback
from xml.dom import minidom

import flask

import datacube_ows
from datacube_ows.ogc_exceptions import WMSException


class _Cfg:
    def response_headers(self, d):
        return dict(d)


def test_traceback_lines_are_escaped():
    marker = ']]><x:script xmlns:x="http://www.w3.org/1999/xhtml">1</x:script><![CDATA['
    app = flask.Flask(
        "t",
        template_folder=os.path.join(
            os.path.dirname(datacube_ows.__file__), "templates"
        ),
    )
    with app.test_request_context("/"):
        try:
            int(marker)
        except ValueError as e:
            exc = WMSException(f"Unexpected server error: {e!s}", http_response=500)
            body, status, _ = exc.exception_response(
                _Cfg(), traceback=traceback.format_exception(e)
            )
            assert status == 500
            doc = minidom.parseString(body)
            assert len(doc.getElementsByTagName("x:script")) == 0
            assert "<x:script" not in body
