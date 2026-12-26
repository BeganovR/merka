from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import re
import socket
import time
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

import aiohttp
from yarl import URL

SEARCH_TIMEOUT = 12
SEARCH_RESULTS = 5
MAX_REDIRECTS = 6
HTML_LIMIT = 4 * 1024 * 1024
VK_ARTICLE_HOSTS = {"vk.ru", "vk.com"}
HTML_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,text/plain;q=0.8",
    "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.7",
}


def manufacturer_catalog(brand: str, category: str) -> str | None:
    if brand.casefold().strip(" «»\"") == "цезарь" and re.search(r"\bблин(?:ы|чик\w*|ов|а)?\b", category.casefold()):
        return "https://pkm-group.ru/brands/caesar/products/blinchiki/"
    return None


def public_url(value: str) -> bool:
    try:
        url = urlsplit(value)
        host = url.hostname or ""
        if url.scheme != "https" or not host or url.username or url.password or url.port not in {None, 443}:
            return False
        if host.lower().rstrip(".") in {"localhost", "localhost.localdomain"} or host.endswith((".local", ".internal")):
            return False
        try:
            return ipaddress.ip_address(host).is_global
        except ValueError:
            return "." in host and len(value) <= 1500
    except ValueError:
        return False


class PublicResolver(aiohttp.abc.AbstractResolver):
    async def resolve(self, host, port=0, family=socket.AF_INET):
        addresses = await asyncio.get_running_loop().getaddrinfo(host, port, family=family, type=socket.SOCK_STREAM)
        if not addresses or any(not ipaddress.ip_address(item[4][0]).is_global for item in addresses):
            raise OSError("Non-public source address")
        return [{"hostname": host, "host": item[4][0], "port": port, "family": item[0],
                 "proto": item[2], "flags": socket.AI_NUMERICHOST} for item in addresses]

    async def close(self):
        pass


class PageText(HTMLParser):
    def __init__(self, *, preserve_rows=False):
        super().__init__(convert_charrefs=True)
        self.preserve_rows = preserve_rows
        self.hidden = 0
        self.parts = []
        self.brand_parts = []
        self.brand_tag = None
        self.heading = []
        self.in_heading = False
        self.open_graph_name = ""
        self.page_title = []
        self.in_title = False
        self.image_urls = []
        self.image_context = []
        self.product_links = []
        self.catalog_links = []
        self.anchor = None

        self.product_nodes = []
        self.ld_parts = None
        self.json_parts = None
        self.json_states = []

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "script" and (attributes.get("type") or "").lower() == "application/ld+json":
            self.ld_parts = []
        elif tag == "script" and len(self.json_states) < 4 and (
            (attributes.get("type") or "").lower() == "application/json"
            or attributes.get("id") in {"__NEXT_DATA__", "__NUXT_DATA__"}
        ):
            self.json_parts = []
        if tag in {"script", "style", "noscript", "template"}:
            self.hidden += 1
        if tag == "title":
            self.in_title = True
        if self.preserve_rows and tag == "tr" and not self.hidden:
            self.parts.append("\n")
        if not self.hidden and tag == "meta" and attributes.get("property") in ("og:image", "og:image:secure_url"):
            self.image_urls.append(attributes.get("content"))
        if not self.hidden and tag not in {"area", "base", "br", "col", "embed", "hr", "img", "input",
                                            "link", "meta", "param", "source", "track", "wbr"}:
            self.image_context.append((tag, attributes.get("class") or ""))
        if not self.hidden and tag == "img":
            context = " ".join(cls for _, cls in self.image_context[-3:]) + " " + (attributes.get("class") or "")
            if attributes.get("itemprop") == "image" or re.search(
                r"(?:product|card-content|product-detail)[_ -]+(?:mobile-)?(?:img|image|photo|gallery)", context, re.I
            ):
                self.image_urls.append(attributes.get("data-zoom-image") or attributes.get("data-src") or attributes.get("src"))
        if tag == "a" and (attributes.get("itemprop") == "url" or re.search(
            r"(?:catalog|product)[_ -]*(?:card|item)[_ -]*(?:body|title|link)", attributes.get("class") or "", re.I
        )):
            self.product_links.append(attributes.get("href"))
        if tag == "a" and not self.hidden and len(self.catalog_links) < 1200:
            self.anchor = (attributes.get("href"), [])
        if not self.hidden and tag == "h1" and not self.heading:
            self.in_heading = True
        if not self.hidden and tag == "meta" and attributes.get("property") == "og:title":
            self.open_graph_name = attributes.get("content") or ""
        if not self.hidden and self.brand_tag is None:
            if "product-brand" in (attributes.get("class") or "").split() or attributes.get("itemprop") == "brand":
                brand = attributes.get("content")
                if brand:
                    self.brand_parts.append(brand)
                elif tag not in {"meta", "link", "img", "input"}:
                    self.brand_tag = tag

    def handle_endtag(self, tag):
        if tag == "a" and self.anchor:
            href, parts = self.anchor
            title = " ".join(" ".join(parts).split())
            if href and title:
                self.catalog_links.append((href, title[:180]))
            self.anchor = None
        if tag == "script" and self.ld_parts is not None:
            try:
                data = json.loads("".join(self.ld_parts))
                nodes = data if isinstance(data, list) else [data]
                for node in nodes:
                    if isinstance(node, dict):
                        graph = node.get("@graph")
                        for entry in [node, *(graph if isinstance(graph, list) else [])]:
                            if not isinstance(entry, dict):
                                continue
                            kinds = entry.get("@type")
                            if "Product" in (kinds if isinstance(kinds, list) else [kinds]):
                                self.product_nodes.append(entry)
            except (ValueError, RecursionError):
                pass
            self.ld_parts = None
        if tag == "script" and self.json_parts is not None:
            try:
                self.json_states.append(json.loads("".join(self.json_parts)))
            except (ValueError, RecursionError):
                pass
            self.json_parts = None
        if tag == "title":
            self.in_title = False
        for i in range(len(self.image_context) - 1, -1, -1):
            if self.image_context[i][0] == tag:
                del self.image_context[i:]
                break
        if tag == "h1":
            self.in_heading = False
        if self.preserve_rows and tag == "tr" and not self.hidden:
            self.parts.append("\n")
        if tag in {"script", "style", "noscript", "template"}:
            self.hidden = max(0, self.hidden - 1)
        if tag == self.brand_tag:
            self.brand_tag = None

    def handle_data(self, data):
        if self.ld_parts is not None:
            self.ld_parts.append(data)
        if self.json_parts is not None:
            self.json_parts.append(data)
        if not self.hidden:
            if self.anchor:
                self.anchor[1].append(data)
            if self.in_title:
                self.page_title.append(data)
            self.parts.append(" ".join(data.split()) if self.preserve_rows else data)
            if self.in_heading:
                self.heading.append(data)
            if self.brand_tag:
                self.brand_parts.append(data)

    def product_metadata(self, page_url=""):
        title = " ".join(" ".join(self.heading).split()) or self.open_graph_name
        products = self.product_nodes
        if len(products) > 1:
            products = [p for p in products if title and str(p.get("name") or "").casefold() == title.casefold()]
        product = products[0] if len(products) == 1 else {}
        name = product.get("name")
        brand = product.get("brand")
        if isinstance(brand, dict):
            brand = brand.get("name")
        if not isinstance(brand, str) or not brand.strip():
            brand = " ".join(" ".join(self.brand_parts).split())
        gtins = [str(product.get(key, "")).strip() for key in ("gtin", "gtin8", "gtin12", "gtin13", "gtin14")]
        fields = {"product_name": (title or (name if isinstance(name, str) else ""))[:300],
                  "product_brand": brand[:160],
                  "product_gtins": [code for code in gtins if code.isascii() and code.isdigit() and len(code) in {8, 12, 13, 14}]}
        page_host = (urlsplit(page_url).hostname or "").removeprefix("www.")
        for organisation in (product.get("manufacturer"), product.get("brand")):
            homepage = organisation.get("url") if isinstance(organisation, dict) else None
            if isinstance(homepage, str) and public_url(homepage):
                url = urlsplit(homepage)
                if (url.hostname or "").removeprefix("www.") == page_host and not url.path.strip("/"):
                    fields["brand_website"] = True
        raw_images = product.get("image") or []
        if not isinstance(raw_images, list):
            raw_images = [raw_images]
        images = []
        for raw in [*raw_images, *self.image_urls]:
            if isinstance(raw, dict):
                raw = raw.get("contentUrl") or raw.get("url")
            if not isinstance(raw, str) or not raw.strip():
                continue
            image_url = urljoin(page_url, raw)
            if public_url(image_url) and image_url not in images:
                original = re.sub(r"(/upload/)resize_cache/(iblock/[^/]+/)\d+_\d+_\d+/", r"\1\2", image_url, count=1)
                if original != image_url and original not in images:
                    images.append(original)
                images.append(image_url)
        fields["product_images"] = images[:3]
        fields["page_title"] = " ".join(" ".join(self.page_title).split())[:300]
        links = dict.fromkeys(urljoin(page_url, link) for link in self.product_links if link)
        fields["product_links"] = [link for link in links if public_url(link) and
                                   urlsplit(link).hostname == urlsplit(page_url).hostname and link != page_url][:6]
        page_path = urlsplit(page_url).path.rstrip("/")
        if page_path:
            children = {}
            for href, name in self.catalog_links:
                url = urljoin(page_url, href)
                child = urlsplit(url)
                if (child.hostname == urlsplit(page_url).hostname and public_url(url)
                        and child.path.rstrip("/").startswith(page_path + "/") and not child.fragment):
                    children.setdefault(url, name)
            fields["catalog_links"] = list(children.items())[:600]
        if fields.get("product_images") and re.search(
            r"производственн(?:ая|ое) (?:компания|корпорация|предприятие) [^.!?]{1,90}"
            r"(?:крупнейший|российский|ведущий) производитель", " ".join(self.parts), re.I
        ):
            fields["brand_website"] = True
        return {key: value for key, value in fields.items() if value}

    def embedded_nutrition(self, title):
        def normalized_title(value):
            return re.sub(r"[^\w]+", " ", value.casefold().replace("ё", "е")).strip()

        if not title:
            return ""
        expected = normalized_title(title)
        candidates = set()
        nodes = [*self.json_states, *self.product_nodes]
        for _ in range(25000):
            if not nodes:
                break
            node = nodes.pop()
            if isinstance(node, list):
                nodes.extend(node)
            if not isinstance(node, dict):
                continue
            nodes.extend(node.values())
            name = node.get("name") or node.get("title")
            if not isinstance(name, str) or normalized_title(name) != expected:
                continue
            for key, basis in (("nutritionPer100g", "100 г"), ("nutritionPer100ml", "100 мл"),
                               ("nutrition_per_100g", "100 г"), ("nutrition_per_100ml", "100 мл"),
                               ("nutrition", None)):
                values = node.get(key)
                if not isinstance(values, dict):
                    continue
                if not basis:
                    serving = str(values.get("servingSize") or values.get("basis") or "").lower().strip(". ")
                    basis = {"100g": "100 г", "100ml": "100 мл"}.get(serving.replace(" ", ""))
                if not basis:
                    continue
                fields = []
                for label, aliases in (
                    ("ккал", ("kcal", "calories", "energyKcal")), ("белки", ("protein", "proteinContent")),
                    ("жиры", ("fat", "fatContent")), ("углеводы", ("carbs", "carbohydrates", "carbohydrateContent")),
                ):
                    amount = next((values[alias] for alias in aliases if alias in values), None)
                    match = re.fullmatch(r"(\d{1,4}(?:[.,]\d{1,8})?)\s*(?:ккал|kcal|г|g)?", str(amount).strip(), re.I)
                    if match:
                        fields.append((label, match[1].replace(",", ".")))
                if len(fields) == 4:
                    candidates.add((basis, tuple(fields)))
        if len(candidates) != 1:
            return ""
        basis, fields = candidates.pop()
        kcal, *macros = fields
        return f"{title} — на {basis}: {kcal[1]} ккал, " + ", ".join(f"{key} {value} г" for key, value in macros)


class WebSearch:
    def __init__(self):
        self._semaphore = asyncio.Semaphore(3)
        self._cache = {}
        self._session: aiohttp.ClientSession | None = None

    async def close(self):
        if self._session is not None:
            session, self._session = self._session, None
            await session.close()

    @staticmethod
    def _lookup(query):
        from ddgs import DDGS
        from ddgs.engines import ENGINES

        logging.getLogger("ddgs").setLevel(logging.CRITICAL)
        deadline = time.monotonic() + SEARCH_TIMEOUT - 1
        for backend, limit in (("yandex", 5), ("google", 5), ("yahoo", 5), ("startpage", 3), ("brave", 3)):
            if backend not in ENGINES["text"]:
                continue
            remaining = int(deadline - time.monotonic())
            if remaining < 1:
                break
            try:
                values = DDGS(timeout=min(limit, remaining)).text(
                    query, region="ru-ru", safesearch="moderate", max_results=SEARCH_RESULTS, backend=backend)
            except Exception:
                continue
            if isinstance(values, list) and any(
                isinstance(value, dict) and isinstance(value.get("href"), str) and public_url(value["href"])
                for value in values
            ):
                return values
        return []

    async def search(self, query: str, *, fresh: bool = False) -> list[dict]:
        query = " ".join(query.split())[:300]
        cached = self._cache.get(query)
        if not fresh and cached and cached[0] > time.monotonic():
            return cached[1]
        try:
            await self._semaphore.acquire()
            task = asyncio.create_task(asyncio.to_thread(self._lookup, query))
            def completed(task):
                self._semaphore.release()
                if not task.cancelled():
                    task.exception()
            task.add_done_callback(completed)
            values = await asyncio.wait_for(asyncio.shield(task), timeout=SEARCH_TIMEOUT)
        except (Exception, asyncio.TimeoutError):
            return []
        result = []
        for value in values if isinstance(values, list) else []:
            if not isinstance(value, dict):
                continue
            link = value.get("href", "")
            if not isinstance(link, str):
                continue
            try:
                valid = public_url(link)
            except ValueError:
                valid = False
            if valid:
                result.append({"title": str(value.get("title", "Источник"))[:150],
                               "body": str(value.get("body", ""))[:400], "uri": link[:1500]})
                if len(result) == SEARCH_RESULTS:
                    break
        if not fresh and result:
            self._cache[query] = (time.monotonic() + 1800, result)
            if len(self._cache) > 100:
                self._cache.pop(next(iter(self._cache)))
        return result

    async def catalog_search(self, *, brand: str, category: str, name: str) -> list[dict]:
        queries = dict.fromkeys((f"{brand} {category} каталог производителя",
                                 f"{brand} {name} пищевая ценность на 100 г"))
        rows = await asyncio.gather(*(self.search(query) for query in queries))
        return list({row["uri"]: row for group in rows for row in group}.values())

    async def restaurant_directory(self):
        page = await self.fetch("https://perek.us/food")
        return page.get("catalog_links", []) if page else []

    async def fetch(self, uri: str) -> dict | None:
        document = await self._fetch(uri, image=False)
        if document and document.pop("retry_plain_headers", False):
            document = await self._fetch(uri, image=False, plain_headers=True)
        if not document or document["body"]:
            return document
        initial = urlsplit(uri)
        retrieved = urlsplit(document["retrieved_uri"])
        if ((initial.hostname or "").removeprefix("www.") in VK_ARTICLE_HOSTS
                and (retrieved.hostname or "").removeprefix("www.") in VK_ARTICLE_HOSTS
                and initial.path.startswith("/@") and retrieved.path == initial.path):
            mobile_uri = f"https://m.vk.com{initial.path}"
            try:
                async with asyncio.timeout(4):
                    mobile = await self._fetch(mobile_uri, image=False)
            except TimeoutError:
                return document
            if mobile and mobile.get("body"):
                final = urlsplit(mobile["retrieved_uri"])
                if ((final.hostname or "").removeprefix("m.").removeprefix("www.") in VK_ARTICLE_HOSTS
                        and final.path == initial.path):
                    return {**mobile, "uri": uri}
        return document

    async def fetch_image(self, uri: str) -> dict | None:
        return await self._fetch(uri, image=True)

    async def _fetch(self, uri: str, *, image: bool, plain_headers=False) -> dict | None:
        if not public_url(uri):
            return None
        try:
            if self._session is None:
                timeout = aiohttp.ClientTimeout(total=9, connect=4)
                connector = aiohttp.TCPConnector(resolver=PublicResolver(), use_dns_cache=False)
                self._session = aiohttp.ClientSession(timeout=timeout, connector=connector, trust_env=False,
                                                      cookie_jar=aiohttp.DummyCookieJar())
            client = self._session
            current = uri
            cookies = aiohttp.CookieJar()
            for hop in range(MAX_REDIRECTS + 1):
                if not public_url(current):
                    return None
                headers = {**HTML_HEADERS, "Accept": "image/jpeg,image/png,image/webp"} if image else (
                    {} if plain_headers else HTML_HEADERS)
                async with client.get(current, allow_redirects=False, headers=headers,
                                      cookies=cookies.filter_cookies(URL(current))) as response:
                    if response.status in {301, 302, 303, 307, 308}:
                        location = response.headers.get("Location")
                        if hop == MAX_REDIRECTS or not location:
                            return None
                        target = urljoin(current, location)
                        if not public_url(target):
                            return None
                        cookies.update_cookies(response.cookies, URL(current))
                        current = target
                        continue
                    types = {"image/jpeg", "image/png", "image/webp"} if image else {
                        "text/html", "text/plain", "application/xhtml+xml"}
                    if response.status == 403 and not image and not plain_headers:
                        return {"retry_plain_headers": True}
                    if response.status != 200 or response.content_type not in types:
                        return None
                    body = bytearray()
                    async for chunk in response.content.iter_chunked(16384):
                        body.extend(chunk)
                        if len(body) > (6 * 1024 * 1024 if image else HTML_LIMIT):
                            return None
                    if image:
                        if not (body.startswith(b"\xff\xd8\xff") or body.startswith(b"\x89PNG\r\n\x1a\n") or
                                body.startswith(b"RIFF") and body[8:12] == b"WEBP"):
                            return None
                        return {"uri": current, "mime": response.content_type, "data": bytes(body)}
                    raw = body.decode(response.charset or "utf-8", errors="replace")
                    page = urlsplit(current)
                    vk_article = ((page.hostname or "").removeprefix("m.").removeprefix("www.") in VK_ARTICLE_HOSTS
                                  and page.path.startswith("/@"))
                    parser = PageText(preserve_rows=True)
                    parser.feed(raw)
                    text = " ".join(parser.parts)
                    text = "\n".join(line for raw_line in text.splitlines() if (line := " ".join(raw_line.split())))
                    if vk_article and text.casefold() in {"вконтакте", "vk"}:
                        text = ""
                    fields = parser.product_metadata(current)
                    embedded = parser.embedded_nutrition(fields.get("product_name"))
                    return {"uri": uri, "body": (embedded + "\n" + text).strip()[:120000],
                            "retrieved_uri": current, **fields}
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError, LookupError):
            return None
        return None
