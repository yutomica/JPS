import requests
import logging
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

class JQuantsApiClient:
    """
    J-Quants API v2 クライアント
    APIキー方式による認証とリクエスト管理を行います。
    """
    BASE_URL = "https://api.jquants.com/v2"

    def __init__(
        self,
        api_key: str,
        connect_timeout: float = 15.0,
        read_timeout: float = 120.0,
        max_retries: int = 3,
        backoff_factor: float = 1.0,
    ):
        self.api_key = api_key
        self.logger = logging.getLogger(self.__class__.__name__)
        self.timeout = (connect_timeout, read_timeout)

        # requests.get() の既定値にはタイムアウトがなく、接続先が応答を返さないと
        # ETL全体が何時間でも停止します。接続確立とレスポンス読み取りを別々に制限し、
        # 一時的な切断・5xx・429だけを指数バックオフ付きで有限回再試行します。
        # allowed_methodsをGETに限定することで、将来更新系APIを追加しても同じ処理を
        # 誤って再送しないようにしています。
        retry_policy = Retry(
            total=max_retries,
            connect=max_retries,
            read=max_retries,
            status=max_retries,
            allowed_methods=frozenset({"GET"}),
            status_forcelist=(429, 500, 502, 503, 504),
            backoff_factor=backoff_factor,
            respect_retry_after_header=True,
            raise_on_status=False,
        )
        adapter = HTTPAdapter(max_retries=retry_policy)
        self.session = requests.Session()
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)

    def get(self, endpoint: str, params: dict = None):
        """
        GETリクエストを送信します。
        自動的に x-api-key ヘッダーを付与します。
        """
        url = f"{self.BASE_URL}{endpoint}"
        
        # v2認証ヘッダー
        headers = {
            "x-api-key": self.api_key
        }
        
        self.logger.debug(f"Fetching data from {url} with params: {params}")
        
        try:
            response = self.session.get(
                url,
                headers=headers,
                params=params,
                timeout=self.timeout,
            )
            
            # 403 Forbidden: APIキーの間違いや権限不足
            if response.status_code == 403:
                self.logger.error("403 Forbidden: API Key is invalid or plan restriction.")
                response.raise_for_status()
                
            # 429はHTTPAdapterですでに上限回数まで再試行済みです。従来の再帰呼び出しは
            # APIが429を返し続けると終了しなかったため、ここでは最終応答を例外化します。
            if response.status_code == 429:
                self.logger.error("Rate limit remained exceeded after bounded retries.")

            if response.status_code == 200:
                return response.json()
            else:
                self.logger.error(f"API Request Failed: {response.status_code} - {response.text}")
                response.raise_for_status()

        except requests.exceptions.RequestException as e:
            self.logger.error(f"Network error occurred: {e}")
            raise

    def close(self):
        """Release pooled HTTP connections held by the client."""
        self.session.close()
