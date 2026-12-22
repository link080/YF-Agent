"""独立查价页复用客服 OCR 的上传边界和真实识图测试。"""
import io
import unittest
from pathlib import Path
from unittest.mock import patch

from hotel_price.server import create_app


class ScreenshotTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app()
        self.client = self.app.test_client()
        self.addCleanup(self.app.extensions["hotel_query_jobs"].shutdown)

    def test_preview_reuses_customer_reader_and_only_returns_query_fields(self):
        with patch("customer.screenshots.read_image", return_value={
            "hotel_name": "全季上海虹桥酒店", "room_type": "高级大床房", "check_in": "2030-12-18",
            "check_out": "2030-12-20", "reference_price": "399", "guest_count": "2"
        }) as reader:
            response = self.client.post('/api/screenshot/preview', data=b'fake-image', content_type='image/png')
        reader.assert_called_once_with(b'fake-image')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(set(response.json["fields"]), {"hotel_name", "room_type", "check_in", "check_out"})
        self.assertEqual(response.headers["Cache-Control"], "no-store")

    def test_upload_limits_and_unreadable_image(self):
        self.assertEqual(self.client.post('/api/screenshot/preview', data=b'x', content_type='text/plain').status_code, 415)
        self.assertEqual(self.client.post('/api/screenshot/preview', data=b'', content_type='image/png').status_code, 413)
        self.assertEqual(self.client.post('/api/screenshot/preview', data=b'x' * (8 * 1024 * 1024 + 1), content_type='image/png').status_code, 413)
        with patch('customer.screenshots.read_image', side_effect=ValueError('bad image')):
            self.assertEqual(self.client.post('/api/screenshot/preview', data=b'x', content_type='image/png').status_code, 422)
        # 图片请求放宽到 8 MB 后，原 JSON 查询仍保持 16 KB 上限。
        self.assertEqual(self.client.post('/api/jobs', json={"message": "x" * 17000}).status_code, 413)

    def test_empty_and_missing_dependencies_return_actionable_result(self):
        with patch('customer.screenshots.read_image', return_value={}):
            response = self.client.post('/api/screenshot/preview', data=b'x', content_type='image/webp')
            self.assertEqual(response.json['fields'], {})
        with patch('customer.screenshots.read_image', side_effect=ImportError('ocr missing')):
            self.assertEqual(self.client.post('/api/screenshot/preview', data=b'x', content_type='image/png').status_code, 503)

    def test_real_local_ocr_screenshot(self):
        from PIL import Image, ImageDraw, ImageFont
        font_path = Path('C:/Windows/Fonts/msyh.ttc')
        if not font_path.exists():
            self.skipTest('Windows Chinese font needed')
        image = Image.new('RGB', (1000, 650), 'white')
        draw = ImageDraw.Draw(image)
        font = ImageFont.truetype(str(font_path), 38)
        for index, line in enumerate(['酒店预订', '全季上海虹桥酒店', '高级大床房',
                                      '2030年12月18日 入住', '2030年12月20日 离店', '2晚 1间 2人']):
            draw.text((50, 30 + 90 * index), line, fill='#222222', font=font)
        data = io.BytesIO()
        image.save(data, format='PNG')
        response = self.client.post('/api/screenshot/preview', data=data.getvalue(), content_type='image/png')
        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(response.json['fields'], {'hotel_name': '全季上海虹桥酒店', 'room_type': '高级大床房',
                                                  'check_in': '2030-12-18', 'check_out': '2030-12-20'})
