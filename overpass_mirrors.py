import os  # Читаем настройку Overpass из окружения.
from threading import Lock  # Защищаем общие настройки при работе нескольких сеансов.
from time import monotonic  # Отсчитываем паузу независимо от изменения системных часов.
from xml.etree import ElementTree  # Проверяем формат ответа OSM XML.

import requests  # Отправляем HTTP-запросы к Overpass.


DEFAULT_MIRRORS = (  # Адреса Overpass в порядке первой попытки.
    "https://maps.vk.com/osm/tools/overpass/api",  # Основной адрес VK Maps.
    "https://maps.mail.ru/osm/tools/overpass/api",  # Резервный адрес VK Maps на домене Mail.ru.
)
configured_url = os.environ.get("GEOSERVICE_OVERPASS_URL")  # Берём адрес сервера, указанный пользователем.
MIRRORS = (configured_url.rstrip("/"),) if configured_url else DEFAULT_MIRRORS  # Явная настройка задаёт один сервер вместо списка.
REQUEST_ERROR = "Не удалось получить данные из Overpass. Повторите запрос позже."  # Сообщение, если получить ответ не удалось.

_lock = Lock()  # Несколько сеансов Streamlit могут обращаться к модулю одновременно.
_preferred = MIRRORS[0]  # Начинаем с первого адреса списка.
_unavailable_until = {}  # Храним срок паузы для каждого недоступного адреса.


class OsmDataError(RuntimeError):  # Общая ошибка получения OSM для бэкенда и интерфейса.
    """Overpass не вернул полный набор данных."""  # Полнота ответа проверяется перед передачей бэкенду.


def _request_xml(url, query):  # Получаем XML по одному адресу.
    if url == DEFAULT_MIRRORS[1] and query.startswith("[out:xml][timeout:18]"):  # Особенность резервного адреса Mail.ru.
        query = query.replace("[timeout:18]", "[timeout:12]", 1)  # Меняем только лимит Overpass, сохраняя теги и границы.
    response = requests.get(  # Выполняем запрос к выбранному зеркалу.
        f"{url}/interpreter",  # Используем конечную точку интерпретатора Overpass.
        params={"data": query},  # Передаём текст поискового запроса.
        headers={"User-Agent": "GeoService-Handbook/1.0"},  # Указываем имя клиента в запросе.
        timeout=(5, 25),  # Ограничиваем подключение и ожидание ответа.
    )
    response.raise_for_status()  # Переводим статус HTTP 4xx или 5xx в исключение.
    root = ElementTree.fromstring(response.content)  # Разбираем тело ответа как XML.
    if root.tag != "osm" or root.find("remark") is not None:  # Проверяем корневой элемент и сообщение о неполном ответе.
        raise OsmDataError("Overpass вернул ошибку или неполный набор объектов.")  # Не передаём бэкенду ошибочный XML.
    return response.content  # Корректный пустой ответ также считается успешным.


def fetch_osm_xml(query):  # Получаем полный ответ с доступного адреса.
    """Возвращает полный ответ первого доступного зеркала."""  # При успешном ответе остальные адреса не опрашиваются.
    global _preferred  # Запоминаем последний успешный адрес на уровне модуля.
    with _lock:  # Считываем порядок адресов и паузы согласованно.
        order = [_preferred] + [url for url in MIRRORS if url != _preferred]  # Ставим последний рабочий адрес первым.
        now = monotonic()  # Берём текущее время для проверки пауз.
        available = [url for url in order if _unavailable_until.get(url, 0) <= now]  # Пропускаем адреса, для которых ещё действует пауза.

    last_error = None  # Сохраняем причину последней неудачи.
    for url in available:  # Пробуем резерв только после неудачи основного запроса.
        cooldown = 30  # Начальная пауза после сбоя в секундах.
        try:  # Пробуем один адрес.
            xml = _request_xml(url, query)  # Запрашиваем данные для текущей области.
        except requests.HTTPError as error:  # Разбираем ошибку статуса HTTP.
            response = error.response  # Извлекаем ответ, связанный с ошибкой.
            if response is not None:  # Проверяем, что сервер успел ответить.
                if response.status_code in {400, 414, 422}:  # При некорректном запросе повтор не поможет.
                    raise OsmDataError(REQUEST_ERROR) from error  # Ошибка самого запроса.
                retry_after = response.headers.get("Retry-After", "").strip()  # Читаем срок ожидания, который прислал сервер.
                if retry_after.isascii() and retry_after.isdecimal():  # Распознаём длительность паузы в секундах.
                    cooldown = max(cooldown, int(retry_after))  # При необходимости увеличиваем локальную паузу.
            last_error = error  # Сохраняем ошибку сервера для диагностики.
        except (requests.RequestException, ElementTree.ParseError, OsmDataError) as error:  # Обрабатываем сетевой сбой, повреждённый или неполный XML.
            last_error = error  # Сохраняем причину для дальнейшего сообщения.
        else:  # Получен полный ответ от текущего адреса.
            with _lock:  # Обновляем общие данные о зеркалах.
                _preferred = url  # Следующий запрос начнётся с рабочего зеркала.
                _unavailable_until.pop(url, None)  # Убираем прежнюю паузу для ответившего сервера.
            return xml  # Возвращаем XML для разбора геометрий.

        with _lock:  # Атомарно обновляем паузу для недоступного адреса.
            _unavailable_until[url] = monotonic() + cooldown  # Вычисляем время следующей допустимой попытки.

    if isinstance(last_error, OsmDataError):  # Проверяем, есть ли готовое сообщение Overpass.
        raise last_error  # Передаём содержательную причину сбоя.
    raise OsmDataError(REQUEST_ERROR) from last_error  # Возвращаем общую ошибку с причиной в цепочке исключений.
