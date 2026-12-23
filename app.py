from html import escape  # Экранируем текст пользовательских слоёв в подсказках HTML.
import logging  # Записываем подробности неожиданных ошибок в журнал.

import streamlit as st  # Streamlit строит интерфейс геосервиса.

import folium  # Folium создаёт карту Leaflet.
from folium.features import GeoJsonTooltip   # Всплывающие подсказки
from folium.plugins import Draw              # Инструменты рисования

from streamlit_folium import st_folium  # Встраивает карту Folium в Streamlit.

import branca.colormap as cm  # Цветовая шкала карты.

from backend import OsmDataError, load_presets, run_analysis  # Публичные функции бэкенда.


st.set_page_config(  # Настройки страницы задаются до вывода элементов.
    page_title="DPO Geo-Service",    # Заголовок вкладки браузера
    page_icon="🗺️",                   # Иконка (эмодзи или путь к файлу)
    layout="wide",                    # Широкий макет (для карты)
)


for k, v in {  # Значения, с которых начинается новый сеанс.
    "custom_tags": [],    # Пользовательские слои
    "results": None,      # Результаты анализа (GeoDataFrame)
    "drawing": None,      # Последняя нарисованная область
    "bbox": None,         # Её ограничивающий прямоугольник
    "map_center": [55.75, 37.62],  # При открытии карта центрируется на Москве.
    "map_zoom": 11,  # Начальный уровень масштабирования.
    "analysis_pending": False,  # Запрос анализа ждёт обработки.
    "analysis_error": None,  # Сообщение об ошибке расчёта.
    "custom_layer_error": None,  # Сообщение об ошибке в форме слоя.
}.items():  # Добавляем каждое начальное значение отдельно.
    st.session_state.setdefault(k, v)  # Состояние сохраняется при повторных запусках скрипта.

presets = load_presets()  # Читаем предустановленные слои из JSON.
LAYER_METRICS = {"Количество объектов": "count", "Длина линий": "length", "Площадь полигонов": "area"}  # Соответствие между подписью в форме и методом расчёта.

def save_map_selection():  # Обработчик изменений на карте.
    """Сохраняет выбор до повторной отрисовки боковой панели."""  # Эта функция выполняется перед повторной отрисовкой.
    map_state = st.session_state.get("map", {})  # Получаем данные последнего события карты.
    if map_state.get("center"):  # Проверяем, передал ли компонент центр карты.
        center = map_state["center"]  # Центр приходит как словарь координат.
        st.session_state.map_center = [center["lat"], center["lng"]]  # Сохраняем положение между отрисовками.
    if map_state.get("zoom") is not None:  # Масштаб может отсутствовать в событии.
        st.session_state.map_zoom = map_state["zoom"]  # Запоминаем выбранный масштаб.

    drawings = map_state.get("all_drawings")  # Список фигур приходит от инструмента рисования.
    if drawings is None:  # Компонент ещё не передал данные о фигурах.
        return  # Ждём события рисования или удаления.

    drawing = drawings[-1]["geometry"] if drawings else None  # Последняя фигура заменяет прежнюю.
    if drawing == st.session_state.drawing:  # Перемещение карты и смена масштаба сохраняют фигуру.
        return  # Сохраняем текущий результат при неизменной области.

    st.session_state.drawing = drawing  # Запоминаем геометрию выбранной фигуры.
    st.session_state.results = None  # Старый результат относится к другой области.
    st.session_state.analysis_error = None  # Сообщение предыдущего расчёта больше не актуально.
    if drawing is None:  # Пустое значение означает, что фигуру удалили.
        st.session_state.bbox = None  # Удалённая фигура не задаёт область запроса.
    else:  # Для нарисованной фигуры вычисляем границы.
        lons, lats = zip(*drawing["coordinates"][0])  # Разделяем долготы и широты внешнего контура.
        st.session_state.bbox = (min(lons), min(lats), max(lons), max(lats))  # Возвращаем границы в порядке запад, юг, восток, север.


def request_analysis():  # Обработчик кнопки запуска.
    st.session_state.analysis_pending = True  # Запрашиваем расчёт при очередной отрисовке.
    st.session_state.analysis_error = None  # Очищаем сообщение прошлой попытки.


def clear_results():  # Обработчик кнопки очистки результата.
    st.session_state.results = None  # Убираем предыдущий слой H3.
    st.session_state.analysis_error = None  # Сбрасываем сообщение о сбое анализа.


def add_custom_layer():  # Обрабатываем отправку формы своего слоя.
    state = st.session_state  # Берём значения из состояния текущего сеанса.
    name = state.c_name.strip()  # Удаляем внешние пробелы в названии.
    key = state.c_key.strip()  # Читаем ключ тега OpenStreetMap.
    value = state.c_value.strip()  # Читаем значение тега OpenStreetMap.
    used_names = {tag["name"].casefold() for tag in presets + state.custom_tags}  # Собираем занятые названия без учёта регистра.
    used_names.update({"geometry", "h3_index", "index_score"})  # Резервируем имена выходных столбцов.
    if not (name and key and value):  # Для слоя требуются название и обе части тега.
        state.custom_layer_error = "Заполните название слоя, OSM key и OSM value."  # Сообщаем, что обязательные поля не заполнены.
    elif name.casefold() in used_names:  # Проверяем, занято ли название.
        state.custom_layer_error = "Выберите другое название слоя."  # Просим выбрать уникальное имя.
    else:  # Данные формы прошли проверку.
        state.custom_layer_error = None  # Очищаем сообщение предыдущей попытки.
        state.custom_tags.append({  # Добавляем новую конфигурацию слоя.
            "name": name,  # Подпись слоя на панели.
            "key": key,  # Ключ фильтра при запросе OSM.
            "value": value,  # Точное значение фильтра OSM.
            "buffer": state.c_buffer,  # Начальный радиус влияния в метрах.
            "metric": LAYER_METRICS[state.c_metric],  # Вид показателя для буферного анализа.
        })


def remove_custom_layer(index):  # Обработчик удаления пользовательского слоя.
    st.session_state.custom_tags.pop(index)  # Удаляем слой из списка текущего сеанса.


results_geo = st.session_state.results  # Результат последнего расчёта хранится в WGS 84.
has_results = results_geo is not None  # Проверяем, есть ли данные для карты и экспорта.
results_json = results_geo.to_json(drop_id=True) if has_results else None  # Один GeoJSON для слоя и экспорта.


map_col, control_col = st.columns([5, 2])  # Карта слева, панель управления справа.


with control_col:  # Наполняем правую колонку.
    st.markdown("### 🌍 Геоаналитический сервис")  # Заголовок панели.
    st.caption("Буферный анализ инфраструктуры на H3‑сетке по данным OpenStreetMap")  # Объясняем назначение сервиса.

    status_placeholder = st.empty()  # Здесь появятся индикатор расчёта или сообщение об ошибке.

    if st.session_state.bbox:  # Показываем статус выбора области.
        st.success("Область выбрана на карте")  # Подтверждаем выбор фигуры.
        st.caption("Для расчёта используется прямоугольник по крайним координатам фигуры.")  # Объясняем область расчёта для полигона.
    else:  # В сеансе ещё нет выбранной области.
        st.warning("Слева на карте нарисуйте прямоугольник или полигон для анализа")  # Подсказываем, как начать анализ.

    btn_run_col, btn_clear_col = st.columns(2)  # Кнопки анализа и очистки.

    btn_run_col.button(  # Кнопка постановки расчёта.
        "Запустить анализ",  # Подпись кнопки запуска.
        type="primary",              # Выделенный стиль (синяя кнопка)
        width="stretch",  # Кнопка занимает всю ширину своей колонки.
        on_click=request_analysis,  # Передаём событие обработчику запуска.
    )

    btn_clear_col.button(  # Кнопка сброса результата.
        "Очистить результат",  # Подпись кнопки очистки.
        width="stretch",  # Кнопка занимает всю ширину своей колонки.
        disabled=not has_results,    # Неактивна, если нет результатов
        on_click=clear_results,  # Передаём событие обработчику очистки.
    )

    if results_geo is not None:  # Экспорт доступен после успешного расчёта.
        st.download_button(  # Экспорт результата.
            "🗺️ Экспорт результата (GeoJSON)",  # Подпись кнопки выгрузки.
            results_json,                 # Данные для скачивания
            "results.geojson",            # Имя файла
            "application/geo+json",       # MIME-тип
            on_click="ignore",  # Скачивание не перезапускает страницу.
            width="stretch",  # Кнопка экспорта занимает ширину панели.
        )

    st.markdown("---")  # Горизонтальный разделитель

    h3_res = st.select_slider(  # Выбор разрешения H3.
        "Разрешение H3‑сетки",  # Подпись шкалы детализации.
        options=[7, 8, 9, 10],    # Допустимые значения
        value=9                   # По умолчанию
    )

    st.markdown("---")  # Отделяем разрешение от настроек слоёв.

    st.markdown("**Предустановленные слои**")  # Заголовок списка готовых слоёв.

    preset_names = [p["name"] for p in presets]  # Имена слоёв для списка выбора.

    selected_names = st.multiselect(  # Виджет выбора нескольких слоёв.
        "Выберите слои:",  # Подпись поля выбора.
        options=preset_names,  # Предлагаем названия из файла конфигурации.
        default=preset_names[:2],    # По умолчанию первые два
    )

    selected_tags = [p.copy() for p in presets if p["name"] in selected_names]  # Копируем настройки перед правкой радиусов.

    with st.expander("Добавить свой слой"), st.form("custom_layer"):  # Форма отправляет поля вместе.
        st.text_input("Название слоя", key="c_name")  # Поле отображаемого названия.
        st.text_input("OSM key", key="c_key", placeholder="amenity")  # Пример ключа тега OSM.
        st.text_input("OSM value", key="c_value", placeholder="pharmacy")  # Пример значения тега OSM.
        st.number_input(  # Поле начального радиуса.
            "Буфер (м)",  # Подпись с единицами измерения.
            min_value=100,  # Нижний допустимый радиус в метрах.
            max_value=3000,  # Верхний допустимый радиус в метрах.
            value=800,  # Начальный радиус нового слоя.
            step=100,  # Шаг изменения радиуса в метрах.
            key="c_buffer"  # Ключ поля для обработчика формы.
        )

        st.selectbox("Показатель слоя", list(LAYER_METRICS), key="c_metric")  # Выбираем число объектов, длину или площадь.
        st.form_submit_button("Добавить слой", on_click=add_custom_layer)  # Передаём заполненные поля обработчику.
        if st.session_state.custom_layer_error:  # Проверяем результат проверки формы.
            st.warning(st.session_state.custom_layer_error)  # Показываем, что нужно исправить.

    for i, t in enumerate(st.session_state.custom_tags):  # Список добавленных слоёв.
        cc1, cc2 = st.columns([4, 1])  # Отводим больше места названию слоя, чем кнопке.
        cc1.text(t["name"])  # Показываем название пользовательского слоя.
        cc2.button("✖", key=f"del_{t['name']}", on_click=remove_custom_layer, args=(i,))  # Привязываем удаление к позиции этого слоя.

    all_tags = selected_tags + [tag.copy() for tag in st.session_state.custom_tags]  # Все выбранные слои.

    st.markdown("---")  # Отделяем выбор слоёв от их настроек.

    weights = {}  # Сюда запишем веса по именам слоёв.

    if all_tags:  # Настройки нужны, если выбран хотя бы один слой.
        st.markdown("**Буферы и веса признаков**")  # Заголовок параметров буферного анализа.
        st.caption("Если все веса равны нулю, индекс равен среднему по слоям.")  # Объясняем поведение при нулевых весах.

        for tag in all_tags:  # Показываем одну пару настроек на слой.
            col_buf, col_w = st.columns([2, 1])  # Выделяем отдельные колонки для радиуса и веса.

            with col_buf:  # В первой колонке находится радиус.
                tag["buffer"] = st.number_input(  # Радиус буфера слоя.
                    f"{tag['name']} (м)",  # Указываем название слоя и единицу измерения.
                    min_value=100,  # Минимально допустимый радиус.
                    max_value=3000,  # Максимально допустимый радиус.
                    value=int(tag.get("buffer", 800)),  # Берём радиус слоя или 800 м по умолчанию.
                    step=100,  # Меняем радиус с шагом в 100 м.
                    key=f"buf_{tag['name']}",  # Ключ виджета зависит от имени слоя.
                )

            with col_w:  # Во второй колонке находится вес.
                weights[tag["name"]] = st.slider(  # Отрицательный вес уменьшает итоговый балл.
                    "Вес",  # Подпись шкалы веса.
                    min_value=-1.0,  # Нижняя граница допускает отрицательное влияние.
                    max_value=1.0,  # Верхняя граница положительного влияния.
                    value=0.0,         # По умолчанию нейтральный
                    step=0.05,  # Шаг изменения веса.
                    key=f"w_{tag['name']}",  # Храним настройку отдельно для каждого слоя.
                )
    else:  # Список выбранных слоёв пуст.
        st.info("Добавьте хотя бы один слой для анализа.")  # Подсказываем условие запуска расчёта.


with map_col:  # Наполняем левую колонку.
    m = folium.Map(  # Базовая карта.
        location=[55.75, 37.62],  # Начальный центр карты в порядке широта, долгота.
        zoom_start=11,  # Уровень приближения при первом открытии.
        tiles=None,  # Подложка добавляется явным вызовом ниже.
        max_bounds=True,  # Ограничиваем перемещение границами мировой карты.
        attribution_control=False,  # Скрываем панель подписи Leaflet.
    )
    folium.TileLayer(  # Подключаем растровую топографическую подложку.
        tiles="https://services.arcgisonline.com/ArcGIS/rest/services/World_Topo_Map/MapServer/tile/{z}/{y}/{x}",  # В адресе Esri индекс строки стоит перед индексом столбца.
        name="Esri World Topographic Map",  # Название базовой карты в списке слоёв.
        attr="Esri World Topographic Map",  # Служебная подпись слоя для Folium.
        max_zoom=19,  # Верхний уровень приближения подложки.
        no_wrap=True,  # Не повторяем растровую подложку за линией перемены дат.
    ).add_to(m)  # Присоединяем базовую подложку к карте.

    drawn_group = folium.FeatureGroup(control=False).add_to(m)  # Создаём отдельную группу фигур выбора области.
    if st.session_state.drawing:  # Восстанавливаем фигуру, если она сохранена.
        ring = st.session_state.drawing["coordinates"][0]  # Берём внешний контур выбранной фигуры.
        folium.Polygon([(lat, lon) for lon, lat in ring], color="#3388ff", fill=True).add_to(drawn_group)  # Приводим координаты контура к порядку, который принимает Folium.

    Draw(  # Инструменты рисования области.
        feature_group=drawn_group,  # Инструмент меняет только фигуры выбора области.
        show_geometry_on_click=False,  # Отключаем окно с координатами фигуры.
        draw_options={  # Задаём доступные инструменты рисования.
            "polyline": False,         # Отключить рисование линий
            "polygon": {"allowIntersection": False},  # Запрещаем самопересечение полигона.
            "circle": False,           # Отключить круги
            "marker": False,           # Отключить маркеры
            "circlemarker": False,     # Отключить круглые маркеры
            "rectangle": True,         # Разрешить прямоугольники
        },
        edit_options={"edit": False},  # Запретить редактирование
    ).add_to(m)  # Присоединяем панель инструментов к карте.

    if has_results:  # Слой H3 появляется после расчёта.
        min_val = float(results_geo["index_score"].min())  # Нижняя граница цветовой шкалы.
        max_val = float(results_geo["index_score"].max())  # Верхняя граница шкалы индекса.

        colormap = cm.StepColormap(  # Ступенчатая шкала от красного к зелёному.
            colors=["#d73027", "#fc8d59", "#fee08b", "#d9ef8b", "#1a9850"],  # Пять цветов для отображения значений.
            vmin=min_val,  # Минимум шкалы берём из текущего результата.
            vmax=max_val,  # Максимум шкалы берём из текущего результата.
            caption="Индекс обеспеченности",  # Подпись легенды на карте.
            max_labels=4,  # Ограничиваем число подписей делений.
        )
        colormap.width = 300  # Задаём ширину легенды в пикселях.

        def style_function(feature):  # Стиль гексагона по значению индекса.
            score = feature["properties"]["index_score"]  # Получаем балл из свойств ячейки.
            return {  # Передаём Leaflet параметры отрисовки.
                "fillColor": colormap(score) if min_val < max_val else "#bdbdbd",  # Для одинаковых баллов используем нейтральную заливку.
                "color": "black",                 # Цвет границы
                "weight": 0.5,                    # Толщина границы
                "fillOpacity": 0.6,               # Прозрачность
            }

        feature_names = [  # Готовим перечень нормированных показателей.
            c for c in results_geo.columns  # Перебираем исходные столбцы результата.
            if c not in ("geometry", "index_score", "h3_index")  # Служебные поля исключаем из списка показателей.
        ]
        tooltip_fields = ["index_score"] + feature_names  # Поля подсказки при наведении.
        tooltip_aliases = ["Индекс (общий):"] + [f"{escape(name)}:" for name in feature_names]  # Экранируем подписи пользовательских слоёв перед показом.

        folium.GeoJson(  # Слой с результатами анализа.
            results_json,  # Используем тот же GeoJSON, что и при экспорте.
            name="Результаты (общий индекс)",  # Подпись в переключателе слоёв.
            style_function=style_function,  # Передаём правило окраски каждой ячейки.
            tooltip=GeoJsonTooltip(  # Подключаем всплывающую подсказку Folium.
                fields=tooltip_fields,  # Перечисляем свойства ячейки для показа.
                aliases=tooltip_aliases,  # Передаём подписи к этим свойствам.
                localize=True,           # Локализация чисел
                sticky=True,             # Подсказка следует за курсором
            ),
            show=True,  # Слой результатов виден сразу после расчёта.
        ).add_to(m)  # Добавляем слой H3 к базовой карте.

        if min_val < max_val:  # Легенда нужна, когда значения различаются.
            colormap.add_to(m)  # Показываем легенду при разных значениях индекса.
            
        with control_col:  # Показываем управление отбором в правой панели.
            threshold = st.slider(  # Создаём ползунок порога.
                "Порог индекса",  # Подпись элемента на странице.
                min_value=-1.0,  # Нижняя граница ползунка.
                max_value=1.0,  # Верхняя граница ползунка.
                value=0.30,  # Выберите начальный порог и объясните его.
                step=0.05,  # Шаг изменения порога.
                key="low_index_threshold",  # Уникальный ключ ползунка.
            )
            low_cells = results_geo[results_geo["index_score"] < threshold]  # Отберите строки results_geo, где index_score строго меньше threshold.
            low_count = len(low_cells)  # Посчитайте строки отобранной таблицы.
            st.caption(f"Ниже порога: {low_count} из {len(results_geo)}")  # Показываем размер отбора.

        if not low_cells.empty:  # Добавляем слой при наличии отобранных ячеек.
            folium.GeoJson(  # Создаём слой выделенных контуров.
                low_cells.to_json(),  # Передаём геометрию только отобранных ячеек.
                name="Ячейки ниже порога",  # Название в переключателе карты.
                style_function=lambda _: {"color": "#253b80", "weight": 4, "fill": False},  # Синий контур без заливки.
                interactive=False,  # Сохраняем подсказки основного слоя.
            ).add_to(m)  # Добавляем контуры на карту.

        folium.LayerControl().add_to(m)  # Переключатель слоёв.
        west, south, east, north = results_geo.total_bounds  # Получаем границы гексагонального слоя.
        m.fit_bounds([[south, west], [north, east]], padding=(30, 30), max_zoom=15)  # Подбираем масштаб под результат и оставляем поля по краям.

    st_folium(  # Встраиваем собранную карту в Streamlit.
        m,  # Передаём карту Folium.
        use_container_width=True,  # Карта занимает всю доступную ширину колонки.
        height=740,  # Высота карты в пикселях.
        key="map",  # Ключ для доступа к событиям компонента.
        center=None if has_results else st.session_state.map_center,  # Без результата восстанавливаем сохранённый центр.
        zoom=None if has_results else st.session_state.map_zoom,  # Без результата восстанавливаем сохранённый масштаб.
        returned_objects=["all_drawings", "center", "zoom"],  # Читаем только события, связанные с областью и видом карты.
        on_change=save_map_selection,  # Передаём события в обработчик выбора области.
    )


with control_col:  # Размещаем состояние расчёта в правой колонке.
    if has_results:  # Показываем сводку при наличии результата.
        scores = results_geo["index_score"]  # Берём итоговый индекс по всем ячейкам.
        st.caption(f"Ячеек H3: {len(results_geo)}")  # Сообщаем размер рассчитанной сетки.
        if scores.nunique() == 1:  # Проверяем, различаются ли баллы между ячейками.
            st.info(f"Индекс одинаков во всех ячейках: {scores.iloc[0]:.3f}.")  # Показываем общее значение для постоянного индекса.

    if st.session_state.analysis_pending:  # Обрабатываем запуск анализа.
        if not st.session_state.bbox:  # Проверяем выбор области.
            st.session_state.analysis_error = "Сначала выберите область на карте!"  # Без выбранной области расчёт начать нельзя.
        elif not all_tags:  # Проверяем, выбран ли хотя бы один слой.
            st.session_state.analysis_error = "Добавьте хотя бы один слой!"  # Просим добавить слой перед стартом.
        else:  # Запускаем расчёт после проверки входов.
            with status_placeholder.container():  # Используем место, отведённое под состояние анализа.
                with st.spinner("Выполняется анализ..."):  # Индикатор на время расчёта.
                    try:  # Отделяем ошибки данных от неожиданных сбоев.
                        result, _ = run_analysis(  # Передаём параметры анализа бэкенду.
                            bbox=st.session_state.bbox,  # Передаём границы выбранной области.
                            tags_config=all_tags,  # Передаём настройки выбранных слоёв.
                            weights=weights,  # Передаём заданные пользователем веса.
                            h3_resolution=h3_res,  # Передаём разрешение H3 с панели.
                        )

                        st.session_state.results = result.to_crs("EPSG:4326")  # Сохраняем результат для карты и экспорта.
                        st.session_state.analysis_pending = False  # Помечаем успешный расчёт завершённым.

                        st.rerun()  # Перерисовываем страницу с результатами.

                    except (ValueError, OsmDataError) as error:  # Обрабатываем ожидаемые ошибки расчёта.
                        st.session_state.analysis_error = str(error)  # Сохраняем объяснение для пользователя.
                    except Exception:  # Перехватываем непредвиденные сбои сервиса.
                        logging.exception("Ошибка анализа H3")  # Записываем сведения об ошибке в журнал.
                        st.session_state.analysis_error = (  # Сохраняем короткое сообщение для панели.
                            "Анализ завершился с ошибкой. Подробности записаны в журнал сервера."  # Указываем, где найти подробности сбоя.
                        )
        st.session_state.analysis_pending = False  # Снимаем флаг после ошибки входов или расчёта.

    if st.session_state.analysis_error:  # Проверяем, сохранилось ли сообщение об ошибке.
        status_placeholder.error(st.session_state.analysis_error)  # Показываем сообщение в выделенном месте.
