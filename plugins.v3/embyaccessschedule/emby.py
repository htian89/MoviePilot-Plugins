"""Emby administrator API used by the weekly access schedule."""

import re

from app.sdk.network import RequestUtils, UrlUtils


class EmbyClient:
    def __init__(self, connection):
        config = connection.config if connection and connection.type == "emby" else {}
        if not config or not config.get("apikey") or not config.get("host"):
            raise ValueError("Emby 连接不可用")
        base = UrlUtils.standardize_base_url(config["host"]).rstrip("/")
        self.base = base if base.endswith("/emby") else base + "/emby"
        self.http = RequestUtils(headers={"X-Emby-Token": config["apikey"]}, timeout=5, verify=True)

    def _request(self, path, *, params=None, policy=None):
        url = f"{self.base}/{path}"
        if policy is None:
            response = self.http.get_res(url, params=params, allow_redirects=False)
        else:
            response = self.http.post_res(url, json=policy, allow_redirects=False)
        if response is None:
            raise ConnectionError("Emby 未响应")
        try:
            code = response.status_code
            if code in (400, 401, 403, 404, 405, 429):
                raise PermissionError(f"Emby 拒绝请求（HTTP {code}）")
            if not 200 <= code < 300:
                raise ConnectionError(f"Emby 请求失败（HTTP {code}）")
            if policy is None:
                return response.json()
        finally:
            response.close()

    def accounts(self, server):
        start = 0
        while True:
            page = self._request("Users/Query", params={"StartIndex": start, "Limit": 100})
            users = page["Items"]
            if not isinstance(users, list):
                raise TypeError("Emby 返回的用户列表无效")
            for user in users:
                policy = user.get("Policy") or {}
                if (policy.get("IsAdministrator") is False and user.get("Name")
                        and user.get("Id") and user.get("ServerId")):
                    yield {"server": server, "server_id": user["ServerId"],
                           "user_id": user["Id"], "name": user["Name"]}
            start += len(users)
            if not users or start >= page.get("TotalRecordCount", start):
                break

    @staticmethod
    def _user_path(user_id):
        if not isinstance(user_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", user_id):
            raise ValueError("Emby 账号标识无效")
        return f"Users/{user_id}"

    def read_user(self, _server_id, user_id):
        # The reconciliation layer checks the returned user and server IDs before writing.
        return self._request(self._user_path(user_id))

    def write_policy(self, user_id, policy):
        self._request(self._user_path(user_id) + "/Policy", policy=policy)
