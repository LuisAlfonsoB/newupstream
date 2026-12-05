FROM mysterysd/wzmlx:v3

WORKDIR /usr/src/app

RUN chmod 777 /usr/src/app
RUN uv venv --system-site-packages

COPY requirements.txt .
RUN uv pip install --no-cache-dir -r requirements.txt

# cloud_indexer's restream tab drives a headless Chromium via Playwright.
RUN python3 -m playwright install --with-deps chromium

COPY . .

CMD ["bash", "start.sh"]
