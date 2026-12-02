#!/usr/bin/env python3
"""Check public media identity, untrusted page parsing and fail-safe outcomes."""
import json
from pathlib import Path
import runpy
import unittest
from email.message import Message
from unittest.mock import patch
from urllib.error import HTTPError

HELPER = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'automation/sbin/mihomo-media-samples'))


class MediaSampleTests(unittest.TestCase):
    def test_instagram_plain_and_nested_json(self):
        url = 'https://video.cdninstagram.com/sample.mp4?token=a&b=2'
        data = json.dumps({'video_url': url})
        self.assertEqual(HELPER['instagram_url'](data), url)
        self.assertEqual(HELPER['instagram_url'](json.dumps({'gql_data': data})), url)

    def test_media_url_boundary(self):
        for url in ['http://video.cdninstagram.com/a', 'https://cdninstagram.com.evil.test/a',
                    'https://user:secret@cdninstagram.com/a', 'https://cdninstagram.com:8443/a',
                    'https://127.0.0.1/a', 'https://cdninstagram.com/a#fragment']:
            with self.subTest(url=url), self.assertRaises(ValueError):
                HELPER['validate_media_url'](url, 'cdninstagram.com')

    def youtube_page(self, **changes):
        item = dict(itag=398, mimeType='video/mp4; codecs="avc1"',
                    url='https://rr1.googlevideo.com/videoplayback?sig=public-signature')
        item.update(changes)
        return dict(
            playabilityStatus={'status': 'OK'}, videoDetails={'videoId': HELPER['YT_ID']},
            streamingData={'adaptiveFormats': [item]})

    def test_youtube_only_direct_fixed_format(self):
        self.assertIn('googlevideo.com', HELPER['youtube_url'](self.youtube_page()))
        for values in [dict(signatureCipher='s=secret'), dict(itag=22),
                       dict(url='https://rr1.googlevideo.com/videoplayback?n=requires-js')]:
            with self.subTest(values=values), self.assertRaises(ValueError):
                HELPER['youtube_url'](self.youtube_page(**values))
        with self.assertRaises(ValueError):
            HELPER['youtube_url']({'playabilityStatus': {'status': 'LOGIN_REQUIRED'}})

    def test_static_x_and_unknown_platform(self):
        result = HELPER['resolve_sample']('x', 'http://127.0.0.1:1', 0)
        self.assertEqual(result['expected_content_type'], 'video/mp4')
        self.assertEqual(result['resolution_bytes'], 0)
        with self.assertRaises(ValueError):
            HELPER['resolve_sample']('other', '', 1)

    def test_resolution_failure_does_not_become_video(self):
        result = HELPER['resolve_sample']('instagram', 'http://127.0.0.1:1', 0)
        self.assertIsNone(result['url'])
        self.assertEqual(result['error'], 'TimeoutError')

    def test_page_redirect_and_size_limit_fail_closed(self):
        class Opener:
            def open(self, *args, **kwargs):
                raise HTTPError('https://www.instagram.com/', 302, 'redirect', {}, None)
        with patch.dict(HELPER['SAMPLER'], {'_sample_opener': lambda proxy: Opener()}):
            result = HELPER['resolve_sample']('instagram', 'http://127.0.0.1:1', 1)
        self.assertIsNone(result['url'])
        self.assertEqual(result['error'], 'PageHTTP302')

        class Response:
            status = 200
            headers = Message()
            headers['Content-Type'] = 'text/html'
            def read1(self, limit):
                return b'x' * limit
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
        class PageOpener:
            def open(self, *args, **kwargs):
                return Response()
        with patch.dict(HELPER['SAMPLER'], {
                '_sample_opener': lambda proxy: PageOpener(),
                '_read_bounded': lambda response, limit, deadline: b'x' * limit}):
            result = HELPER['resolve_sample']('instagram', 'http://127.0.0.1:1', 1)
        self.assertIsNone(result['url'])
        self.assertEqual(result['error'], 'PageTooLarge')

    def test_media_fetch_bounds_hash_and_rejects_redirect(self):
        descriptor = HELPER['resolve_sample']('x', '', 1)
        class Response:
            status = 206
            headers = Message()
            headers['Content-Type'] = 'video/mp4'
            headers['Content-Range'] = 'bytes 0-65535/65536'
            def read1(self, limit):
                return b'a' * limit
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
        class Opener:
            def open(self, request, timeout):
                self.request = request
                return Response()
        opener = Opener()
        with patch.dict(HELPER['SAMPLER'], {
                '_sample_opener': lambda proxy: opener,
                '_read_bounded': lambda response, limit, deadline: b'a' * limit}):
            import time
            result = HELPER['fetch_resolved_sample']('', descriptor, 65536, time.monotonic()+1)
        self.assertTrue(result['success'])
        self.assertEqual(result['bytes'], 65536)
        self.assertEqual(opener.request.get_header('Range'), 'bytes=0-65535')
        self.assertEqual(len(result['content_prefix_sha256']), 64)
        descriptor['url'] = 'http://video.twimg.com/sample.mp4'
        result = HELPER['fetch_resolved_sample']('', descriptor, 65536, time.monotonic()+1)
        self.assertFalse(result['success'])
        self.assertEqual(result['error'], 'InvalidMediaURL')

        class Redirect:
            def open(self, *args, **kwargs):
                raise HTTPError('https://video.twimg.com/', 302, 'redirect', {}, None)
        descriptor = HELPER['resolve_sample']('x', '', 1)
        with patch.dict(HELPER['SAMPLER'], {'_sample_opener': lambda proxy: Redirect()}):
            result = HELPER['fetch_resolved_sample']('', descriptor, 65536, time.monotonic()+1)
        self.assertFalse(result['success'])
        self.assertEqual(result['error'], 'MediaHTTP302')

    def test_youtube_public_context_and_challenge_stop(self):
        page = 'ytInitialPlayerResponse = ' + json.dumps({'playabilityStatus': {'status': 'OK'}})
        page += '; ytcfg.set(' + json.dumps({'VISITOR_DATA': 'public-visitor'}) + ')'
        request = HELPER['youtube_request'](page)
        self.assertEqual(request.get_method(), 'POST')
        self.assertEqual(json.loads(request.data)['context']['client']['visitorData'], 'public-visitor')
        with self.assertRaisesRegex(ValueError, 'VideoNotPlayable'):
            HELPER['youtube_request'](page.replace('"OK"', '"LOGIN_REQUIRED"'))

    def test_partial_timeout_short_body_and_preconnect_timeout(self):
        import time
        class Response:
            status = 206
            headers = Message()
            headers['Content-Type'] = 'video/mp4'
            headers['Content-Range'] = 'bytes 0-65535/65536'
            def __init__(self, pieces):
                self.pieces = iter(pieces)
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def read1(self, limit):
                value = next(self.pieces)
                if isinstance(value, Exception):
                    raise value
                return value
        class Opener:
            def __init__(self, pieces):
                self.pieces = pieces
            def open(self, *args, **kwargs):
                if isinstance(self.pieces, Exception):
                    raise self.pieces
                return Response(self.pieces)
        descriptor = HELPER['resolve_sample']('x', '', 1)
        for pieces, count, error, hashed in [
                ([b'a' * 32768, TimeoutError()], 32768, 'TimeoutError', True),
                ([b'a' * 32768, b''], 32768, 'IncompleteMedia', True),
                ([b'a' * 100, TimeoutError()], 100, 'TimeoutError', False),
                (TimeoutError(), 0, 'TimeoutError', False)]:
            with patch.dict(HELPER['SAMPLER'], {'_sample_opener': lambda proxy: Opener(pieces)}):
                result = HELPER['fetch_resolved_sample']('', descriptor, 65536, time.monotonic()+1)
            self.assertFalse(result['success'])
            self.assertEqual(result['bytes'], count)
            self.assertEqual(result['error'], error)
            self.assertEqual('content_prefix_sha256' in result, hashed)
            self.assertEqual(result['bps'] > 0, hashed)

    def test_media_redirect_allowlist_and_hop_limit(self):
        from urllib.request import Request
        import time
        class Opener:
            def __init__(self, destination, succeed=False):
                self.destination, self.succeed, self.calls = destination, succeed, 0
            def open(self, request, timeout):
                self.calls += 1
                if self.succeed and self.calls == 2:
                    return 'response'
                raise HTTPError(request.full_url, 302, 'redirect', {'Location': self.destination}, None)
        for destination in ['http://rr2.googlevideo.com/a', 'https://evil.test/a',
                            'https://rr2.googlevideo.com:8443/a', 'https://user@rr2.googlevideo.com/a']:
            opener = Opener(destination)
            with patch.dict(HELPER['SAMPLER'], {'_sample_opener': lambda proxy: opener}):
                with self.assertRaises(ValueError):
                    HELPER['open_media']('', Request('https://rr1.googlevideo.com/a'), 'googlevideo.com', time.monotonic()+1)
            self.assertEqual(opener.calls, 1)
        opener = Opener('https://rr2.googlevideo.com/a', succeed=True)
        with patch.dict(HELPER['SAMPLER'], {'_sample_opener': lambda proxy: opener}):
            self.assertEqual(HELPER['open_media']('', Request('https://rr1.googlevideo.com/a'), 'googlevideo.com', time.monotonic()+1), 'response')
        opener = Opener('https://rr2.googlevideo.com/a')
        with patch.dict(HELPER['SAMPLER'], {'_sample_opener': lambda proxy: opener}):
            with self.assertRaises(HTTPError):
                HELPER['open_media']('', Request('https://rr1.googlevideo.com/a'), 'googlevideo.com', time.monotonic()+1)
        self.assertEqual(opener.calls, 3)

    def test_gzip_metadata_limit_and_integrity(self):
        import gzip
        import time
        class Response:
            headers = Message()
            headers['Content-Encoding'] = 'gzip'
            def __init__(self, data):
                self.data = data
            def read1(self, limit):
                chunk, self.data = self.data[:limit], self.data[limit:]
                return chunk
        compressed = gzip.compress(b'public metadata')
        data, wire = HELPER['read_metadata'](Response(compressed), 100, time.monotonic()+1)
        self.assertEqual(data, b'public metadata')
        self.assertEqual(wire, len(compressed))
        with self.assertRaisesRegex(ValueError, 'PageTooLarge'):
            HELPER['read_metadata'](Response(gzip.compress(b'x'*10000)), 100, time.monotonic()+1)
        with self.assertRaisesRegex(ValueError, 'InvalidPageData'):
            HELPER['read_metadata'](Response(compressed[:-4]), 100, time.monotonic()+1)

    def test_youtube_resolver_public_sequence_and_no_challenge_retry(self):
        page = ('ytInitialPlayerResponse = ' + json.dumps({'playabilityStatus': {'status': 'OK'}})
                + ';' + json.dumps({'VISITOR_DATA': 'public-visitor'})).encode()
        class Response:
            status = 200
            def __init__(self, content, content_type):
                self.content = content
                self.headers = Message()
                self.headers['Content-Type'] = content_type
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def read1(self, limit):
                chunk, self.content = self.content[:limit], self.content[limit:]
                return chunk
        class Opener:
            def __init__(self, responses):
                self.responses, self.calls = iter(responses), []
            def open(self, request, **kwargs):
                self.calls.append(request)
                return next(self.responses)
        for challenged in (False, True):
            player = self.youtube_page() if not challenged else {'playabilityStatus': {'status': 'LOGIN_REQUIRED'}}
            opener = Opener([Response(page, 'text/html'), Response(json.dumps(player).encode(), 'application/json')])
            with patch.dict(HELPER['SAMPLER'], {'_sample_opener': lambda proxy: opener}):
                result = HELPER['resolve_sample']('youtube', 'http://127.0.0.1:1', 2)
            self.assertEqual([r.get_method() for r in opener.calls], ['GET', 'POST'])
            self.assertEqual(result['sample_id'], 'youtube:' + HELPER['YT_ID'] + ':398')
            self.assertEqual(bool(result['url']), not challenged)
            if challenged:
                self.assertEqual(result['error'], 'VideoNotPlayable')


if __name__ == '__main__':
    unittest.main()
