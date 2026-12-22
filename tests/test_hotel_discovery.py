"""缺失门店补录、品牌隔离和跨请求缓存回归。"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hotel_price import service, discovery
from utils import hotel_tools

QUERY = '桔子酒店(长春吉大南校前进大街店)'
OFFICIAL = {'酒店名': '桔子长春吉大南校前进大街酒店', '酒店ID': '99990001', '品牌名': '桔子酒店', '城市名': '长春', '城市ID': '220100', '品牌类型': ''}
LOCAL = [{'酒店名': '全季长春吉大南校前进大街酒店', '酒店ID': '9024342', '品牌名': '全季', '城市名': '长春'}]


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.enterContext(patch.object(hotel_tools, 'HOTEL_LOOKUP_CACHE', str(Path(self.folder.name) / 'hotels.json')))

    def payload(self):
        return {'fields': {'hotel_name': QUERY, 'room_type': '大床房', 'check_in': '2099-03-02'}}

    def test_new_branch_is_discovered_and_cached_before_crawling(self):
        def crawl(*args, **kwargs):
            self.assertEqual(kwargs['hotel_id'], OFFICIAL['酒店ID'])
            self.assertEqual(hotel_tools.read_discovered_hotels(), [OFFICIAL])
            return json.dumps({'酒店名': OFFICIAL['酒店名'], '城市': '长春', '品牌': '桔子', '房型': [{'房型名': '大床房', '价格': '399'}]})
        with patch.object(service, 'hotel_database', return_value=LOCAL), \
             patch.object(discovery, 'discover', return_value=([OFFICIAL], None)) as lookup, \
             patch.object(hotel_tools, 'search_hotel_price', side_effect=crawl):
            self.assertEqual(service.query(self.payload())['status'], 'success')
            lookup.assert_called_once()
        self.assertIn(OFFICIAL, hotel_tools._load_hotel_db())

    def test_missing_target_never_falls_back_to_same_location_other_brand(self):
        with patch.object(service, 'hotel_database', return_value=LOCAL), \
             patch.object(discovery, 'discover', return_value=(LOCAL, None)), \
             patch.object(hotel_tools, 'search_hotel_price') as crawl:
            response = service.query(self.payload())
            self.assertEqual(response['status'], 'not_found')
            crawl.assert_not_called()
            self.assertEqual(hotel_tools.read_discovered_hotels(), [])

    def test_offline_search_has_precise_error(self):
        with patch.object(service, 'hotel_database', return_value=LOCAL), \
             patch.object(discovery, 'discover', return_value=([], '官网搜索暂时不可用')):
            response = service.query(self.payload())
            self.assertIn('本地酒店库暂未收录', response['reply'])
            self.assertIn('官网搜索暂时不可用', response['reply'])

    def test_records_require_official_name_and_id(self):
        self.assertEqual(discovery.records_from_response({'data': {'hotelList': [
            {'hotelName': OFFICIAL['酒店名'], 'hotelId': 123, 'cityName': '长春'},
            {'hotelName': '缺少ID'}, {'hotelId': 42}, {'hotelName': '无效', 'hotelId': 'https://wrong.test'}
        ]}})[0]['酒店ID'], '123')
        self.assertEqual(len(discovery.records_from_response({'hotelList': [{'hotelName':'x','hotelId':None}]})), 0)

    def test_multiple_branches_still_need_selection(self):
        branches = [{**OFFICIAL, '酒店名': name, '酒店ID': str(index)} for index, name in enumerate([
            '桔子长春吉大南校前进大街东酒店', '桔子长春吉大南校前进大街西酒店'], start=90001)]
        with patch.object(service, 'hotel_database', return_value=LOCAL), \
             patch.object(discovery, 'discover', return_value=(branches, None)), \
             patch.object(hotel_tools, 'search_hotel_price') as crawl:
            response = service.query(self.payload())
            self.assertEqual(response['status'], 'select_hotel')
            self.assertEqual(len(response['candidates']), 2)
            crawl.assert_not_called()

    def test_autocomplete_does_not_treat_brand_or_place_ids_as_hotel_ids(self):
        rows = discovery.records_from_response({'code':200,'content':[
            {'name':OFFICIAL['酒店名'],'id':'9031847','type':'Hotel','searchKey':'HotelIds','cityName':'长春'},
            {'name':'长春所有的桔子酒店','id':'16','type':'HotelStyle','searchKey':'HotelStyle'},
            {'name':'吉林大学','id':'123456','type':'POI','searchKey':'PoiIds'}
        ]})
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]['酒店ID'],'9031847')

    def test_brackets_and_standard_name_resolve_to_same_cached_hotel(self):
        hotel_tools.cache_discovered_hotels([OFFICIAL])
        for name in [QUERY, '桔子酒店（长春吉大南校前进大街店）', OFFICIAL['酒店名']]:
            candidates = service.candidates_for(name, [*LOCAL, *hotel_tools.read_discovered_hotels()])
            self.assertEqual(candidates[0]['hotel_id'], OFFICIAL['酒店ID'])
            self.assertTrue(candidates[0]['exact'])
