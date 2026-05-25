import httpx
import asyncio
import urllib.request

async def test():
    url = "https://www.linkedin.com/in/this-definitely-doesnt-exist-12345"
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "gzip, deflate, br",
        "Connection": "keep-alive",
        "Upgrade-Insecure-Requests": "1",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Sec-Fetch-User": "?1",
        "sec-ch-ua": '"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";v="99"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
    }
    
    async with httpx.AsyncClient(headers={"User-Agent": "Mozilla/5.0", "csrf-token": "ajax:8675309"}, follow_redirects=False, http2=True) as client:
        resp = await client.get("https://www.linkedin.com/voyager/api/identity/profiles/siddharth-lal-606128200/profileView")
        print("Valid voyager status:", resp.status_code)
        
        resp2 = await client.get("https://www.linkedin.com/voyager/api/identity/profiles/this-definitely-doesnt-exist-12345/profileView")
        print("Invalid voyager status:", resp2.status_code)




asyncio.run(test())

def test_urllib():
    url = "https://www.linkedin.com/in/siddharth-lal-606128200"
    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'})
    try:
        with urllib.request.urlopen(req) as response:
            print("Valid urllib status:", response.status)
            print("URL:", response.url)
    except urllib.error.HTTPError as e:
        print("Valid urllib error:", e.code)

    url2 = "https://www.linkedin.com/in/this-definitely-doesnt-exist-12345"
    req2 = urllib.request.Request(url2, headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'})
    try:
        with urllib.request.urlopen(req2) as response:
            print("Invalid urllib status:", response.status)
            print("URL2:", response.url)
    except urllib.error.HTTPError as e:
        print("Invalid urllib error:", e.code)

test_urllib()
