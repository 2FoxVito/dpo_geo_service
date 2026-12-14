import geopandas as gpd  # Таблицы с геометриями и пространственные операции.

import pandas as pd  # Табличные данные.

import numpy as np  # Векторные вычисления.

import h3  # Индексы гексагональной сетки.

import osmnx as ox  # Преобразует OSM XML в геометрии.

from shapely.geometry import box, Polygon  # Прямоугольник по координатам и произвольный полигон.

from sklearn.preprocessing import MinMaxScaler  # Масштабирование показателей до диапазона [0, 1].

import json  # Читаем конфигурацию и экранируем строки тегов.
from pathlib import Path  # Формируем пути к файлам проекта.
from tempfile import TemporaryDirectory  # Создаём временный каталог для XML перед чтением OSMnx.

from osmnx._errors import InsufficientResponseError  # OSMnx так сообщает об отсутствии подходящих объектов.
from overpass_mirrors import OsmDataError as OsmDataError, fetch_osm_xml  # Загрузка с зеркал и класс ошибки для фронтенда.


CRS_GEO = "EPSG:4326"  # WGS 84 для запроса OSM и координат сетки H3.
MAX_CELLS = 10_000  # Ограничение количества ячеек в одном расчёте.
PRESETS_FILE = Path(__file__).with_name("tags_presets.json")  # Ищем файл пресетов рядом с модулем.


def load_presets(filepath=PRESETS_FILE):  # Загружаем настройки предустановленных слоёв.
    """
    Загружает пресеты тегов из JSON-файла конфигурации.

    Зачем выносить конфигурацию в файл?
    ------------------------------------
    1. Изменение параметров без редактирования кода
    2. Возможность иметь несколько конфигураций для разных задач
    3. Упрощение развёртывания (DevOps может менять настройки)
    4. Версионирование конфигурации отдельно от кода

    Параметры:
    ----------
    filepath : str
        Путь к JSON-файлу с конфигурацией

    Возвращает:
    -----------
    list[dict]
        Список словарей вида:
        {
            "name": "Школы",           # Отображаемое имя
            "key": "amenity",          # OSM-ключ
            "value": "school",         # OSM-значение
            "buffer": 1600             # Радиус буфера в метрах
        }

    Пример:
    -------
    >>> presets = load_presets()
    >>> presets[0]["name"]
    'Школы'
    """
    with open(filepath, "r", encoding="utf-8") as f:  # UTF-8 сохраняет кириллицу в названиях.
        return json.load(f)["presets"]  # Берём список из файла настроек.


def load_osm_data(bbox, tags_config, crs):  # Получаем выбранные объекты OpenStreetMap.
    """
    Загружает объекты OSM для прямоугольника (west, south, east, north).
    Переводит каждый слой в ту же метрическую проекцию, что и сетка H3.
    """
    west, south, east, north = bbox  # Координаты прямоугольника в WGS 84.
    osm_bbox = f"{south:.7f},{west:.7f},{north:.7f},{east:.7f}"  # Overpass ожидает порядок юг, запад, север, восток.
    tag_pairs = sorted({(tag["key"], tag["value"]) for tag in tags_config})  # Убираем повторные теги и упорядочиваем запрос.
    conditions = "".join(  # Собираем условия для всех слоёв.
        f"nwr[{json.dumps(key, ensure_ascii=False)}={json.dumps(value, ensure_ascii=False)}]({osm_bbox});"  # Формируем фильтр для узлов, путей и отношений.
        for key, value in tag_pairs  # Добавляем отдельное условие для каждой пары тегов.
    )
    query = f"[out:xml][timeout:18];({conditions});(._;>;);out;"  # Один запрос для всех слоёв. Оператор > добавляет узлы геометрий.
    osm_xml = fetch_osm_xml(query)  # Получаем ответ через модуль выбора зеркала.

    osm_tags = {key: sorted({value for tag_key, value in tag_pairs if tag_key == key}) for key, _ in tag_pairs}  # Группируем допустимые значения по ключам для OSMnx.
    with TemporaryDirectory() as temp_dir:  # OSMnx читает XML из файла. Временная копия удаляется после разбора.
        osm_file = Path(temp_dir) / "area.osm"  # Формируем путь к файлу внутри временного каталога.
        osm_file.write_bytes(osm_xml)  # Сохраняем ответ для чтения OSMnx.
        try:  # Пробуем собрать пространственные объекты из XML.
            objects = ox.features_from_xml(osm_file, polygon=box(*bbox), tags=osm_tags).to_crs(crs)  # Собираем геометрии и приводим их к локальной проекции.
        except InsufficientResponseError:  # Overpass ответил, но в области нет подходящих объектов.
            objects = gpd.GeoDataFrame(geometry=[], crs=crs)  # Создаём пустой слой с корректной системой координат.

    data = {}  # Готовим отдельную таблицу для каждого слоя.
    for tag in tags_config:  # Разбираем результаты по конфигурации слоёв.
        key, value = tag["key"], tag["value"]  # Берём ключ и значение фильтра текущего слоя.
        if key in objects.columns:  # Ключ появляется в таблице, если он есть у объектов.
            data[tag["name"]] = objects.loc[objects[key].eq(value).fillna(False)]  # Оставляем только объекты с точным значением тега.
        else:  # В ответе нет объектов с этим ключом.
            data[tag["name"]] = objects.iloc[:0]  # Возвращаем пустой слой в той же проекции.

    return data  # Передаём словарь слоёв для расчёта буферов.


def create_h3_grid(bbox, resolution=9):  # Строим гексагоны H3 в исходных координатах.
    """
    Создаёт гексагональную сетку H3 для покрытия заданной области.

    H3 обеспечивает:
    - Глобально уникальные идентификаторы ячеек
    - Иерархическую структуру (агрегация на разных уровнях)
    - Эффективные пространственные операции

    Параметры:
    ----------
    bbox : tuple
        Ограничивающий прямоугольник (west, south, east, north)

    resolution : int
        Разрешение сетки H3 (0-15)
        Чем больше значение, тем мельче ячейки

    Возвращает:
    -----------
    GeoDataFrame
        Таблица с колонками:
        - h3_index: строковый идентификатор ячейки H3
        - geometry: полигон гексагона

    Алгоритм:
    ---------
    1. Создать полигон из bbox
    2. Заполнить полигон индексами H3 (polyfill)
    3. Конвертировать индексы в геометрии
    4. Собрать в GeoDataFrame
    """
    bbox_polygon = box(*bbox)  # *bbox распаковывает tuple в аргументы

    h3_indexes = sorted(h3.polyfill_geojson(  # Отбираем ячейки, чьи центры попали в полигон.
        bbox_polygon.__geo_interface__,  # Shapely передаёт границы в представлении GeoJSON.
        resolution  # Передаём уровень детализации сетки.
    ))

    if not h3_indexes:  # На очень маленьком участке берём ячейку, содержащую его центр.
        west, south, east, north = bbox  # Координаты прямоугольника в WGS 84.
        center_lat = (south + north) / 2  # Вычисляем широту центра области.
        center_lng = (west + east) / 2  # Вычисляем долготу центра области.

        h3_indexes = [h3.geo_to_h3(center_lat, center_lng, resolution)]  # Индекс ячейки по координатам точки.

    h3_geometries = [  # Превращаем индексы ячеек в полигоны.
        Polygon(h3.h3_to_geo_boundary(h, geo_json=True))  # Вершины в порядке «долгота, широта».
        for h in h3_indexes  # Получаем геометрию каждого индекса.
    ]

    h3_gdf = gpd.GeoDataFrame(  # Связываем индексы с полигонами.
        {
            'h3_index': h3_indexes,     # Для связывания данных
            'geometry': h3_geometries    # Для пространственных операций
        },
        crs="EPSG:4326"  # H3 работает в географических координатах
    )

    return h3_gdf  # Возвращаем геометрию и индекс каждой ячейки.


def analyze_h3_cell(geom, data, tags_config):  # Считаем показатели в буфере одной ячейки.
    """
    Считает объекты, длину линий или площадь полигонов в буфере ячейки.
    Метрика задаётся для всего слоя, поэтому порядок объектов на неё не влияет.
    """
    results = {}  # Готовим место для результата по каждому слою.
    for tag in tags_config:  # Обрабатываем слои по очереди.
        name = tag["name"]  # Берём название для столбца результата.
        gdf = data[name]  # Получаем геометрию текущего слоя.
        if gdf.empty:  # У пустого слоя нет объектов для расчёта.
            results[name] = 0.0  # Записываем нулевой показатель.
            continue  # Переходим к следующему слою.

        buffer_zone = geom.buffer(tag.get("buffer", 800))  # Строим буфер в метрах вокруг гексагона.

        positions = gdf.sindex.query(buffer_zone, predicate="intersects", sort=True)  # Индекс отбирает пересечения без полного просмотра слоя.
        metric = tag.get("metric", "count")  # По умолчанию показатель равен числу объектов.
        if metric == "count":  # Для счётчика достаточно числа пересечений.
            results[name] = float(len(positions))  # Записываем количество найденных объектов.
        else:  # Для длины и площади нужны геометрии.
            geometries = gdf.geometry.iloc[positions]  # Берём только объекты, пересекающие буфер.
            if metric == "length":  # Показатель длины применим к линиям.
                lines = geometries[geometries.geom_type.isin(["LineString", "MultiLineString"])]  # Отбираем линейные и составные линейные объекты.
                results[name] = lines.intersection(buffer_zone).length.sum()  # Суммируем длину частей линий внутри буфера.
            elif metric == "area":  # Показатель площади применим к полигонам.
                polygons = geometries[geometries.geom_type.isin(["Polygon", "MultiPolygon"])]  # Отбираем полигоны и составные полигоны.
                results[name] = polygons.intersection(buffer_zone).area.sum()  # Суммируем площадь частей полигонов внутри буфера.
            else:  # В конфигурации указан неизвестный показатель.
                raise ValueError(f"Неизвестный показатель слоя «{name}».")  # Указываем проблемный слой в сообщении.

    return results  # Возвращаем показатели для текущей ячейки.


def run_analysis(bbox, tags_config, weights=None, h3_resolution=9):  # Выполняем полный расчёт территории.
    """
    Выполняет полный цикл геоанализа территории.

    Это точка входа в бэкенд — единственная функция,
    которую вызывает фронтенд. Реализует паттерн "Фасад",
    скрывая сложность внутренней логики.

    Этапы пайплайна:
    ----------------
    1. Создание H3-сетки
    2. Загрузка данных из OSM
    3. Буферный анализ ячеек
    4. Нормализация показателей
    5. Расчёт композитного индекса

    Параметры:
    ----------
    bbox : tuple
        Область анализа (west, south, east, north)

    tags_config : list[dict]
        Конфигурация слоёв

    weights : dict[str, float], optional
        Веса для расчёта индекса
        Ключи — названия слоёв, значения — веса [-1, 1]

    h3_resolution : int
        Разрешение сетки H3

    Возвращает:
    -----------
    tuple(GeoDataFrame, dict)
        - GeoDataFrame с результатами по ячейкам
        - Исходные данные OSM (для дополнительной визуализации)
    """

    feature_names = [tag["name"] for tag in tags_config]  # Готовим имена столбцов признаков.
    if not feature_names:  # Проверяем, задан хотя бы один слой.
        raise ValueError("Добавьте хотя бы один слой.")  # Объясняем, почему анализ нельзя запустить.
    normalized_names = [name.strip().casefold() for name in feature_names]  # Сравниваем имена без регистра и внешних пробелов.
    reserved_names = {"geometry", "h3_index", "index_score"}  # Сохраняем служебные поля за результатом анализа.
    if (  # Проверяем корректность имён слоёв.
        "" in normalized_names  # Отклоняем пустые имена.
        or reserved_names.intersection(normalized_names)  # Отклоняем совпадения со служебными полями.
        or len(set(normalized_names)) != len(feature_names)  # Проверяем уникальность имён.
    ):
        raise ValueError("Имена слоёв должны быть уникальными и не совпадать со служебными полями.")  # Сообщаем об ошибке, пока расчёт ещё не начат.

    west, south, east, north = bbox  # Координаты прямоугольника в WGS 84.
    if not (-180 <= west < east <= 180 and -80 <= south < north <= 84):  # Проверяем порядок координат и диапазон широт UTM.
        raise ValueError("Выберите область в пределах долгот ±180° и широт 80° ю. ш. — 84° с. ш.")  # Подсказываем допустимые географические границы.
    if east - west > 5 or north - south > 3:  # Ограничиваем размер области в градусах.
        raise ValueError("Область слишком велика для локального анализа. Выберите меньший участок.")  # Просим выделить меньший участок.

    area = gpd.GeoSeries([box(*bbox)], crs=CRS_GEO)  # Создаём границы области в WGS 84.
    metric_crs = area.estimate_utm_crs()  # Локальная UTM подходит для измерений в метрах.
    area_m2 = area.to_crs(metric_crs).area.iloc[0]  # Измеряем площадь участка в квадратных метрах.
    if area_m2 / h3.hex_area(h3_resolution, unit="m^2") > MAX_CELLS:  # Оцениваем размер сетки до построения.
        raise ValueError("Сетка слишком велика. Уменьшите область или разрешение H3.")  # Предлагаем уменьшить участок или уровень детализации.

    h3_gdf = create_h3_grid(bbox, h3_resolution).to_crs(metric_crs)  # Переводим сетку в метрическую проекцию.
    if len(h3_gdf) > MAX_CELLS:  # Проверяем фактическое количество ячеек.
        raise ValueError("Сетка слишком велика. Уменьшите область или разрешение H3.")  # Останавливаем расчёт сетки сверх лимита.

    grid_bounds = box(*h3_gdf.total_bounds)  # Получаем общий прямоугольник всех ячеек.
    max_buffer = max(tag.get("buffer", 800) for tag in tags_config)  # Находим максимальный радиус среди выбранных слоёв.
    expanded = grid_bounds.buffer(max_buffer)  # Учтём объекты за границей участка, если они попадают в буферы.
    query_bbox = gpd.GeoSeries([expanded], crs=metric_crs).to_crs(CRS_GEO).total_bounds  # Возвращаем границы запроса в WGS 84.
    if query_bbox[2] - query_bbox[0] > 180:  # Проверяем, не обернулись ли долготы через ±180°.
        raise ValueError("Буфер пересекает линию перемены дат. Выберите меньший участок дальше от неё.")  # Предлагаем выбрать область дальше от линии перемены дат.
    data = load_osm_data(tuple(query_bbox), tags_config, metric_crs)  # Загружаем исходные слои для всех буферов.

    cell_results = [analyze_h3_cell(geom, data, tags_config) for geom in h3_gdf.geometry]  # Расчёт по всем ячейкам.
    metrics = pd.DataFrame(cell_results, columns=feature_names)  # Собираем показатели в порядке столбцов признаков.

    normalized = MinMaxScaler().fit_transform(metrics)  # Каждый показатель масштабируется отдельно. Постоянный даёт ноль.
    h3_gdf[feature_names] = normalized  # Записываем нормированные показатели в таблицу ячеек.

    weights_array = np.array([weights.get(name, 0.0) if weights else 0.0 for name in feature_names])  # Сопоставляем веса столбцам признаков.
    total_weight = np.abs(weights_array).sum()  # Сумма модулей сохраняет знак вклада каждого признака.
    if total_weight:  # Используем заданные веса, если есть ненулевые.
        h3_gdf["index_score"] = normalized @ (weights_array / total_weight)  # Считаем взвешенную сумму нормированных показателей.
    else:  # Все веса нулевые или отсутствуют.
        h3_gdf["index_score"] = normalized.mean(axis=1)  # Даём каждому показателю равный вклад.

    return h3_gdf, data  # Возвращаем таблицу ячеек и исходные слои.
