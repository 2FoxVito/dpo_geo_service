import unittest  # Используем стандартный запуск тестов Python.
from unittest.mock import patch  # Подменяем сетевые вызовы и зависимости в тестах.

import geopandas as gpd  # Создаём тестовые слои с геометриями.
import numpy as np  # Проверяем совпадение массивов чисел.
import requests  # Создаём образцы HTTP-ответов и сетевых ошибок.
from shapely.geometry import LineString, Point, box  # Строим точки, линии и прямоугольники.

import overpass_mirrors  # Сбрасываем состояние зеркал перед каждым тестом.
from backend import OsmDataError, analyze_h3_cell, load_osm_data, run_analysis  # Проверяем публичные функции расчёта и загрузки.


class GeoServiceTests(unittest.TestCase):  # Набор проверок геосервиса.
    def setUp(self):  # Начинаем каждый тест с одинакового состояния.
        self.enterContext(patch.object(overpass_mirrors, "_preferred", overpass_mirrors.MIRRORS[0]))  # Первым считаем адрес из настроек.
        self.enterContext(patch.object(overpass_mirrors, "_unavailable_until", {}))  # Очищаем паузы после ошибок предыдущих тестов.

    def test_metrics_use_the_buffer_and_ignore_geometry_order(self):  # Проверяем обрезку по буферу и независимость от порядка объектов.
        cell = box(0, 0, 100, 100)  # Задаём квадратную исходную ячейку.
        point = Point(20, 20)  # Точка лежит внутри ячейки.
        school = box(110, 30, 115, 40)  # Полигон школы находится в пределах буфера.
        line = LineString([(-100, 50), (200, 50)])  # Линия пересекает ячейку и выходит за буфер.
        park = box(105, 50, 130, 70)  # Парк попадает в буфер только частично.
        tags = [  # Настраиваем три разных показателя.
            {"name": "Школы", "metric": "count", "buffer": 20},  # Школы считаем по числу объектов.
            {"name": "Дорожки", "metric": "length", "buffer": 20},  # Дорожки считаем по длине.
            {"name": "Парки", "metric": "area", "buffer": 20},  # Парки считаем по площади.
        ]
        data = {  # Создаём три тестовых пространственных слоя.
            "Школы": gpd.GeoDataFrame(geometry=[point, school]),  # Слой школ содержит точку и полигон.
            "Дорожки": gpd.GeoDataFrame(geometry=[point, line]),  # В слой дорог добавляем точку для проверки отбора линий.
            "Парки": gpd.GeoDataFrame(geometry=[point, park]),  # В слой парков добавляем точку для проверки отбора площадей.
        }
        expected = {"Школы": 2.0, "Дорожки": 140.0, "Парки": 300.0}  # Указываем ожидаемые значения каждого показателя.
        self.assertEqual(analyze_h3_cell(cell, data, tags), expected)  # Сопоставляем расчёт с известным результатом.
        reversed_data = {name: layer.iloc[::-1] for name, layer in data.items()}  # Меняем порядок геометрий в каждом слое.
        self.assertEqual(analyze_h3_cell(cell, reversed_data, tags), expected)  # Проверяем, что перестановка сохраняет показатели.

    @patch("overpass_mirrors.requests.get")  # Подменяем обращение к сети.
    def test_overpass_empty_response_is_distinct_from_a_failure(self, get):  # Проверяем различие между пустым ответом и ошибкой.
        tags = [{"name": "Школы", "key": "amenity", "value": "school"}]  # Запрашиваем один слой школ.
        bbox = (37.6, 55.7, 37.61, 55.71)  # Задаём небольшой участок для прогона.
        get.return_value.content = b'<osm version="0.6"/>'  # Имитируем корректный ответ без объектов.
        self.assertTrue(load_osm_data(bbox, tags, "EPSG:32637")["Школы"].empty)  # Ожидаем пустой слой вместо ошибки.

        get.return_value.content = b'<osm><remark>Timed out</remark></osm>'  # Имитируем ответ прерванного запроса.
        with self.assertRaises(OsmDataError):  # Ожидаем ошибку получения данных.
            load_osm_data(bbox, tags, "EPSG:32637")  # Проверяем реакцию загрузчика на неполный ответ.

        overpass_mirrors._unavailable_until.clear()  # Разрешаем попытку для следующего сценария.
        get.side_effect = requests.Timeout()  # Имитируем тайм-аут соединения.
        with self.assertRaises(OsmDataError):  # Проверяем, что тайм-аут также даёт ошибку.
            load_osm_data(bbox, tags, "EPSG:32637")  # Запускаем загрузку при сетевом сбое.

    @patch("overpass_mirrors.requests.get")  # Подставляем известный ответ вместо сети.
    def test_overpass_splits_the_combined_response_by_exact_tags(self, get):  # Проверяем разделение ответа по точным значениям тегов.
        tags = [  # Задаём набор запрашиваемых слоёв.
            {"name": "Школы", "key": "amenity", "value": "school"},  # Первый объект фильтруем по тегу школы.
            {"name": "Поликлиники", "key": "amenity", "value": "clinic"},  # Второй объект фильтруем по тегу поликлиники.
            {"name": "Парки", "key": "leisure", "value": "park"},  # Для парков ожидаем корректный пустой слой.
        ]
        get.return_value.content = b'''<osm version="0.6">
          <node id="1" lat="55.705" lon="37.603"><tag k="amenity" v="school"/></node>
          <node id="2" lat="55.706" lon="37.604"><tag k="amenity" v="clinic"/></node>
        </osm>'''  # Завершаем тестовый XML с двумя объектами.
        layers = load_osm_data((37.6, 55.7, 37.61, 55.71), tags, "EPSG:32637")  # Разбираем ответ и переводим объекты в UTM.
        self.assertEqual({name: len(layer) for name, layer in layers.items()}, {  # Сравниваем размеры всех полученных слоёв.
            "Школы": 1, "Поликлиники": 1, "Парки": 0,  # По одному учреждению каждого вида и ни одного парка.
        })
        get.assert_called_once()  # Убеждаемся, что для всех слоёв хватило одного запроса.

    @patch("overpass_mirrors.requests.get")  # Подменяем сетевой клиент для проверки порядка вызовов.
    def test_overpass_uses_reserve_after_http_504_and_remembers_it(self, get):  # Проверяем переключение на резерв и повторное использование.
        primary, reserve = overpass_mirrors.DEFAULT_MIRRORS  # Берём основной и резервный адреса проекта.
        failed = requests.Response()  # Создаём ответ недоступного сервера.
        failed.status_code = 504  # Основной адрес отвечает тайм-аутом шлюза.
        success = requests.Response()  # Создаём корректный ответ резервного адреса.
        success.status_code = 200  # Резерв сообщает об успешном выполнении.
        success._content = b'<osm version="0.6"/>'  # Пустой валидный XML достаточно для проверки транспорта.
        get.side_effect = [failed, success, success]  # Имитируем сбой, успех резерва и ещё один успех.
        query = "[out:xml][timeout:18];node(0,0,1,1);out;"  # Пример запроса с обычным лимитом Overpass.

        with patch.object(overpass_mirrors, "MIRRORS", (primary, reserve)):  # Задаём пары зеркал для этого сценария.
            with patch.object(overpass_mirrors, "_preferred", primary):  # В начале проверяем основной адрес.
                self.assertEqual(overpass_mirrors.fetch_osm_xml(query), success.content)  # Первый запрос получает XML через резерв.
                self.assertEqual(overpass_mirrors.fetch_osm_xml(query), success.content)  # Повторный запрос начинает с резерва.

        self.assertEqual([call.args[0] for call in get.call_args_list], [  # Проверяем фактический порядок обращений.
            f"{primary}/interpreter", f"{reserve}/interpreter", f"{reserve}/interpreter",  # Ожидаем основной адрес и два обращения к резерву.
        ])
        reserve_query = "[out:xml][timeout:12];node(0,0,1,1);out;"  # На резерве меняется только лимит времени.
        self.assertEqual([call.kwargs["params"]["data"] for call in get.call_args_list], [  # Сверяем отправленный текст запроса.
            query, reserve_query, reserve_query,  # Основное зеркало сохраняет исходный лимит.
        ])

    @patch("overpass_mirrors.requests.get")  # Изолируем тест от реальных сетевых запросов.
    def test_invalid_overpass_query_is_sent_once(self, get):  # Проверяем поведение при неверном запросе.
        response = requests.Response()  # Создаём образец ошибочного ответа.
        response.status_code = 400  # Сервер отклонил запрос как некорректный.
        get.return_value = response  # Оба обращения получили бы этот ответ.

        with self.assertRaises(OsmDataError):  # Ожидаем ошибку загрузки для клиента.
            overpass_mirrors.fetch_osm_xml("invalid query")  # Передаём некорректный запрос модулю зеркал.

        get.assert_called_once()  # Проверяем, что копия неверного запроса не ушла на резерв.

    @patch("backend.load_osm_data")  # Подменяем загрузку OSM пространственной выборкой теста.
    def test_signed_weights_and_query_padding(self, load):  # Проверяем запас за границами и противоположные веса.
        bbox = (37.58, 55.74, 37.64, 55.76)  # Задаём область анализа для тестового расчёта.
        tags = [{"name": name, "buffer": 800} for name in ("Школы", "Метро")]  # Оба слоя используют одинаковый радиус.

        def nearby_objects(query_bbox, tags_config, crs):  # Передаём заранее заданные точки вместо вызова Overpass.
            self.assertLess(query_bbox[0], bbox[0])  # Запрос выходит западнее выбранного участка.
            self.assertGreater(query_bbox[2], bbox[2])  # Запрос выходит восточнее выбранного участка.
            return {  # Возвращаем оба слоя в требуемой проекции.
                "Школы": gpd.GeoDataFrame(geometry=[Point(37.578, 55.75)], crs=4326).to_crs(crs),  # Школа располагается за исходной границей участка.
                "Метро": gpd.GeoDataFrame(geometry=[Point(37.62, 55.75)], crs=4326).to_crs(crs),  # Вход в метро находится внутри участка.
            }

        load.side_effect = nearby_objects  # Подключаем тестовые объекты к загрузчику.
        result, _ = run_analysis(bbox, tags, {"Школы": 1.0, "Метро": -1.0})  # Запускаем расчёт с весами равной величины и разных знаков.
        scores = result["index_score"]  # Берём итоговые значения индекса.
        self.assertGreater(scores.max(), 0)  # Проверяем наличие положительных баллов.
        self.assertLess(scores.min(), 0)  # Проверяем наличие отрицательных баллов.
        np.testing.assert_allclose(scores, (result["Школы"] - result["Метро"]) / 2)  # Сравниваем индекс с ожидаемой нормированной разностью.

    @patch("backend.load_osm_data")  # Заменяем загрузчик, чтобы проверить отсутствие вызовов.
    def test_large_grid_is_rejected_before_fetching_osm(self, load):  # Проверяем, что слишком большая сетка отклоняется заранее.
        with self.assertRaisesRegex(ValueError, "Сетка слишком велика"):  # Ожидаем ошибку ограничения размера сетки.
            run_analysis((37.2, 55.4, 38.0, 56.0), [{"name": "Школы"}], h3_resolution=10)  # Выбираем большую область и мелкие ячейки.
        load.assert_not_called()  # Сетевой запрос не должен был начаться.


if __name__ == "__main__":  # Обрабатываем запуск файла как самостоятельной программы.
    unittest.main()  # Запускаем тесты из этого файла.
