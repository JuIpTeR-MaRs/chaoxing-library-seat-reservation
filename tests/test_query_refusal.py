"""The school's own refusal message must reach the user (2026-12-06)."""

import unittest

from query_available_seats import available_seats, room_open_hint, school_refusal


class FakeResponse:
    def __init__(self, url="", text="", status_code=200):
        self.url = url
        self.text = text
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class FakeRequests:
    def __init__(self, response):
        self.response = response
        self.params = None

    def get(self, url, params=None, **kwargs):
        self.params = params
        return self.response


class FakeClient:
    def __init__(self, response):
        self.requests = FakeRequests(response)


class SchoolRefusalTests(unittest.TestCase):
    def test_message_is_read_from_the_error_redirect(self):
        response = FakeResponse(
            url="https://office.chaoxing.com/front/apps/reserve/error/code/500"
                "?msg=%E5%BD%93%E5%89%8D%E5%8C%BA%E5%9F%9F%E6%9C%AA%E5%88%B0%E5%BC%80%E6%94%BE%E9%A2%84%E7%BA%A6%E6%97%B6%E9%97%B4")
        self.assertEqual(school_refusal(response),
                         "当前区域未到开放预约时间")

    def test_a_plain_page_has_no_refusal(self):
        self.assertEqual(school_refusal(FakeResponse(url="https://office.chaoxing.com/x",
                                                     text="<html>seat</html>")), "")

    def test_room_hint_comes_from_the_room_metadata(self):
        self.assertEqual(
            room_open_hint({"reserveBeforeDay": 1, "reserveBeforeTime": "22:00"}),
            "；该区域每天 22:00 开放次日预约")
        self.assertEqual(room_open_hint({}), "")
        self.assertEqual(room_open_hint(None), "")

    def test_the_school_reason_reaches_the_exception(self):
        url = ("https://office.chaoxing.com/front/apps/reserve/error/code/500"
               "?msg=%E5%BD%93%E5%89%8D%E5%8C%BA%E5%9F%9F%E6%9C%AA%E5%88%B0%E5%BC%80%E6%94%BE%E9%A2%84%E7%BA%A6%E6%97%B6%E9%97%B4")
        client = FakeClient(FakeResponse(url=url, text="<html>no fid</html>"))
        with self.assertRaises(RuntimeError) as raised:
            available_seats(client, "2026-12-07", "11035", "10:00", "21:00",
                            room={"reserveBeforeDay": 1, "reserveBeforeTime": "22:00"})
        message = str(raised.exception)
        self.assertIn("当前区域未到开放预约时间", message)
        self.assertIn("11035", message)
        self.assertIn("每天 22:00 开放次日预约", message)


if __name__ == "__main__":
    unittest.main()
