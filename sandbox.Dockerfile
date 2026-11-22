# Образ песочницы для кода, который пишет модель.
#
# Собирается один раз. Без контекста сборки: в папке бота лежат базы,
# сессии и .env — передавать их докеру незачем.
#   docker build -t telegram-bot-sandbox - < sandbox.Dockerfile
#
# Внутри контейнера сети нет, поэтому доставить библиотеку на лету
# невозможно — всё нужное кладём заранее, при сборке.
#
# torch и tensorflow сюда сознательно не входят: это гигабайты, а на сервере
# 3,7 ГБ памяти на всё, и контейнеру дан максимум SANDBOX_MEMORY (1 ГБ) —
# нейросети в нём не обучить и не запустить. Модели для NLP (spaCy, NLTK) тоже: без скачанных
# словарей они бесполезны, а с текстом сама модель справляется лучше.

FROM python:3.12-slim-trixie

# Системные библиотеки: без них не соберутся и не заработают matplotlib
# (шрифты, свободный тип), pillow (jpeg, png), lxml (xml) и weasyprint
# (pango — вёрстка HTML в PDF). stockfish — шахматный движок для chess;
# Debian кладёт его в /usr/games, которого нет в PATH, поэтому ссылка.
RUN apt-get update && apt-get install -y --no-install-recommends \
        libfreetype6 \
        libjpeg62-turbo \
        libpng16-16 \
        libxml2 \
        libxslt1.1 \
        fonts-dejavu-core \
        libpango-1.0-0 \
        libpangoft2-1.0-0 \
        libharfbuzz-subset0 \
        stockfish \
    && ln -s /usr/games/stockfish /usr/local/bin/stockfish \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir \
    # Числа и данные
    numpy pandas scipy sympy statsmodels numpy-financial \
    # Машинное обучение (классическое) и графы
    scikit-learn networkx \
    # Графики. matplotlib нужен headless-режим — задаётся ниже через MPLBACKEND
    matplotlib seaborn plotly wordcloud \
    # Изображения
    pillow qrcode opencv-python-headless scikit-image \
    # Оптимизация: расписания, маршруты, раскрой, линейное программирование
    ortools \
    # Химия: молекулы по SMILES, свойства, картинки структур
    rdkit \
    # Геоданные: координаты, полигоны, проекции
    geopandas shapely pyproj \
    # Шахматы (движок stockfish поставлен выше)
    chess \
    # Документы и таблицы
    openpyxl xlsxwriter python-docx python-pptx pypdf reportlab fpdf2 weasyprint tabulate \
    # Разметка и форматы
    beautifulsoup4 lxml html5lib markdown pyyaml jinja2 \
    # Тексты и даты. pymorphy3 — склонение русских слов, num2words — числа прописью
    python-dateutil pytz regex chardet unidecode pymorphy3 num2words \
    # Единицы измерения и правдоподобные тестовые данные (есть локаль ru_RU)
    pint faker \
    # Сеть — на случай, если песочницу запустят с доступом (SANDBOX_NETWORK)
    requests httpx

# Дополнения поверх основного набора — отдельным слоем: основной слой остаётся
# в кеше, и добавить библиотеку можно за минуту, а не за полную пересборку.
# ebooklib — книги EPUB (эссе, сборники «в формате книги»).
RUN pip install --no-cache-dir ebooklib

# Без дисплея matplotlib падает при импорте pyplot — Agg рисует в файл.
ENV MPLBACKEND=Agg
# Кириллица в выводе и в подписях к графикам.
ENV PYTHONIOENCODING=utf-8
ENV LANG=C.UTF-8
# Кеш и настройки пишутся в домашнюю папку, а контейнер работает
# от непривилегированного пользователя — направляем их в /tmp.
ENV HOME=/tmp
ENV MPLCONFIGDIR=/tmp/mpl

WORKDIR /work
