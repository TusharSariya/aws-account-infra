from io import BytesIO
from time import monotonic
import unittest
from unittest.mock import MagicMock, patch

from stream_probe import inspect_stream, probe, ProbeError


FIRST = b'data: {"choices":[{"delta":{"content":"one"}}]}\r\n\r\n'
SECOND = b'data: {"choices":[{"delta":{"content":" two"}}]}\n\n'
FINISH = b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
DONE = b'data: [DONE]\n\n'


class Response(BytesIO):
    status = 200

    def getheader(self, key, default):
        return "text/event-stream; charset=utf-8"


class StreamProbeTests(unittest.TestCase):
    def test_only_counts_timing_and_frames(self):
        stream = Response(b": keepalive\n\n" + FIRST + SECOND + FINISH + DONE)
        result = inspect_stream(stream, monotonic())
        self.assertEqual(set(result), {"text_frames", "first_text_ms", "complete_ms"})
        self.assertEqual(result["text_frames"], 2)
        self.assertLessEqual(result["first_text_ms"], result["complete_ms"])

    def test_rejects_truncated_and_nonstreamed_responses(self):
        with self.assertRaisesRegex(ProbeError, "completion marker"):
            inspect_stream(Response(FIRST + SECOND + FINISH), monotonic())
        with self.assertRaisesRegex(ProbeError, "multiple text frames"):
            inspect_stream(Response(FIRST + FINISH + DONE), monotonic())
        stream = Response(b'{"choices":[]}')
        stream.getheader = lambda key, default: "application/json"
        with self.assertRaisesRegex(ProbeError, "not an SSE response"):
            inspect_stream(stream, monotonic())

    def test_does_not_return_provider_error_body(self):
        body = b'data: {"error":{"message":"provider-private"}}\n\n'
        with self.assertRaisesRegex(ProbeError, "^SSE returned a provider error$"):
            inspect_stream(Response(body), monotonic())

    @patch("stream_probe.HTTPSConnection")
    def test_sends_one_stateless_completion_after_anonymous_denial(self, https):
        anonymous, authenticated = MagicMock(), MagicMock()
        https.side_effect = [anonymous, authenticated]
        anonymous.getresponse.return_value.__enter__.return_value.status = 401
        authenticated.getresponse.return_value = Response(FIRST + SECOND + FINISH + DONE)
        self.assertEqual(probe("chat.example.test", None, "free-model", "fixture-token")["text_frames"], 2)
        anonymous.request.assert_called_once_with("GET", "/api/models")
        authenticated.request.assert_called_once()
        request = authenticated.request.call_args
        self.assertEqual(request.args, ("POST", "/api/chat/completions"))
        self.assertIn('"stream": true', request.kwargs["body"])
        self.assertNotIn("chat_id", request.kwargs["body"])
        self.assertNotIn("session_id", request.kwargs["body"])
        self.assertEqual(request.kwargs["headers"]["Authorization"], "Bearer fixture-token")
        anonymous.close.assert_called_once()
        authenticated.close.assert_called_once()

    @patch("stream_probe.HTTPSConnection")
    def test_never_sends_credential_after_unexpected_anonymous_response(self, https):
        connection = https.return_value
        connection.getresponse.return_value.__enter__.return_value.status = 302
        with self.assertRaisesRegex(ProbeError, "anonymous model request returned HTTP 302"):
            probe("chat.example.test", None, "free-model", "fixture-token")
        connection.request.assert_called_once_with("GET", "/api/models")
        https.assert_called_once()
