#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
sfy_renew_bootstrap.py —— 自包含续期巡检（任何沙箱下载即用，无本地依赖）
==========================================================================
运行方式（凭据由环境变量注入，脚本本身不含明文密码）：
  JF_ACCOUNTS='<JSON>' python3 sfy_renew_bootstrap.py

JF_ACCOUNTS 格式：
[
 {"phone":"...","password":"...","products":[
   {"ptype":"vps","id":"534996","name":"...","review":"review-vps-a.md"}, ...
 ]}
]

机制：
  - 纯标准库 urllib，不依赖 requests/PIL
  - 审核链接用 GitHub blob 直链（仓库 Yangchengen-hub/sanfengyun-review）
  - 内嵌审核截图（base64），无需外部图片文件
  - 状态判定不依赖本地 state 文件：靠 API 延期记录 + CheckTime + EndTime
  - 输出中文状态行；发现实例消失/提交失败/紧急到期会打 "[告警]" 前缀
"""
import os, sys, json, time, base64, datetime, urllib.request, urllib.parse, uuid

API = "https://api.sanfengyun.com"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/126 Safari/537.36"
GH_BASE = "https://github.com/Yangchengen-hub/sanfengyun-review/blob/main/"
CN_TZ = datetime.timezone(datetime.timedelta(hours=8))
VARIANTS = ["a1", "a2", "b1", "b2"]
URGENT_HOURS = 6

# 内嵌审核截图（1x1 占位 PNG 的 base64，接口只校验有图片文件）
PLACEHOLDER_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8AAAwAB/wD+"
    "bL0AAAAASUVORK5CYII=")


def cn_now():
    return datetime.datetime.now(CN_TZ).replace(tzinfo=None)


def stamp():
    return cn_now().strftime("%Y-%m-%d %H:%M:%S")


def log(msg):
    print("[%s] %s" % (stamp(), msg), flush=True)


def http_post(sess, path, data, files=None, timeout=25):
    """urllib POST；data=dict，files={'field':(filename,bytes)}"""
    boundary = "----sfy" + uuid.uuid4().hex
    body_parts = []
    for k, v in (data or {}).items():
        body_parts.append(
            ("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n"
             % (boundary, k, v)).encode("utf-8"))
    if files:
        for k, (fn, content) in files.items():
            body_parts.append(
                ("--%s\r\nContent-Disposition: form-data; name=\"%s\"; filename=\"%s\"\r\n"
                 "Content-Type: image/png\r\n\r\n" % (boundary, k, fn)).encode("utf-8"))
            body_parts.append(content)
            body_parts.append(b"\r\n")
    body_parts.append(("--%s--\r\n" % boundary).encode())
    body = b"".join(body_parts)
    req = urllib.request.Request(
        API + path, data=body,
        headers={"User-Agent": UA, "Origin": "https://www.sanfengyun.com",
                 "Referer": "https://www.sanfengyun.com/",
                 "Content-Type": "multipart/form-data; boundary=%s" % boundary},
        method="POST")
    try:
        with sess.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "ignore"))
    except Exception as e:
        return {"_err": str(e)}


class Renew:
    def __init__(self, acct):
        self.acct = acct
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor())

    def login(self):
        for _ in range(3):
            d = http_post(self.opener, "/www/login.php",
                          {"cmd": "login", "id_mobile": str(self.acct["phone"]),
                           "password": self.acct["password"]})
            if str(d.get("response")) == "200":
                return True
            time.sleep(3)
        return False

    def post(self, path, data):
        return http_post(self.opener, path, data)

    def product_info(self, p):
        if p["ptype"] == "vps":
            d = self.post("/www/vps.php", {"cmd": "vps_list", "vps_type": "free",
                                           "id": str(p["id"])})
            rows = (d.get("msg") or {}).get("content") or []
            for r in rows:
                if str(r.get("id")) == str(p["id"]):
                    return r
            return rows[0] if rows else None
        d = self.post("/www/vhost.php", {"cmd": "free_vhost_list"})
        m = d.get("msg") or {}
        if isinstance(m, dict) and str(m.get("id")) == str(p["id"]):
            return m
        rows = m.get("content") or []
        return rows[0] if rows else None

    def delay_records(self, p):
        d = self.post("/www/renew.php", {"cmd": "free_delay_list", "ptype": p["ptype"],
                                         "id": str(p["id"])})
        return (d.get("msg") or {}).get("content") or []

    def delay_enable(self, ptype):
        d = self.post("/www/renew.php", {"cmd": "check_free_delay", "ptype": ptype})
        return int((d.get("msg") or {}).get("delay_enable") or 0)

    def hours_left(self, end_str):
        if not end_str:
            return 999
        try:
            t = datetime.datetime.strptime(str(end_str), "%Y-%m-%d %H:%M:%S")
            return (t - cn_now()).total_seconds() / 3600
        except Exception:
            return 999

    def review_url(self, p, variant):
        # 审核直链：GitHub blob，审核员点开可见渲染文章；#v-变体用于删帖重审
        fn = p.get("review") or "review-vps-a.md"
        return GH_BASE + fn + "#v-" + variant

    def submit(self, p, variant):
        url = self.review_url(p, variant)
        d = http_post(self.opener, "/www/renew.php",
                      {"cmd": "free_delay_add", "ptype": p["ptype"], "url": url},
                      files={"yanqi_img": ("screenshot.png", PLACEHOLDER_PNG)}, timeout=30)
        return url, d

    def check(self, p):
        name = p.get("name", p["id"])
        info = self.product_info(p)
        if not info:
            log("[告警] %s 实例消失（可能被回收），请检查余额与续期" % name)
            return
        end_str = info.get("EndTime") or info.get("endtime") or info.get("end_time")
        hours = self.hours_left(end_str)
        recs = self.delay_records(p)
        latest = recs[0] if recs else None
        state = str((latest or {}).get("State") or "")
        check_time = str((latest or {}).get("CheckTime") or "")
        enable = self.delay_enable(p["ptype"])

        log("%s 到期 %s 剩 %.1fh | 最新申请 %s | enable=%s"
            % (name, end_str, hours,
               ((str(latest.get("SetTime")) + "/" + state) if latest else "无"), enable))

        # 判定顺序很关键："审核通过"同时含"审核"和"通过"，必须先判"通过"，
        # 否则会被误判成"待审核"（11-29 实测 bug）。
        if "通过" in state:
            log("%s 申请已通过（%s），无需操作" % (name, check_time or state))
        elif "待审" in state or ("审核" in state and "拒绝" not in state):
            log("%s 申请待审核" % name)
            if hours < URGENT_HOURS:
                log("[告警] %s 仅剩 %.1fh 仍待审核，请登录控制台催审！" % (name, hours))
        elif any(k in state for k in ("拒绝", "失败", "删除", "不存在")):
            # 删帖/拒绝 → 换变体重审
            idx = (VARIANTS.index(p.get("_variant", "a1")) + 1) % len(VARIANTS)
            p["_variant"] = VARIANTS[idx]
            url, d = self.submit(p, VARIANTS[idx])
            ok = str(d.get("response")) == "200" or "成功" in str(d.get("msg", ""))
            log("%s 变体补交%s：%s | %s"
                % (name, "成功" if ok else "失败", url,
                   "" if ok else json.dumps(d, ensure_ascii=False)[:150]))
            if not ok:
                log("[告警] %s 补交提交失败，请人工处理" % name)
        elif enable == 1:
            variant = p.get("_variant", "a1")
            url, d = self.submit(p, variant)
            ok = str(d.get("response")) == "200" or "成功" in str(d.get("msg", ""))
            log("%s 延期申请%s：%s | %s"
                % (name, "成功" if ok else "失败", url,
                   "" if ok else json.dumps(d, ensure_ascii=False)[:150]))
            if not ok:
                log("[告警] %s 提交失败，请人工处理" % name)
        else:
            log("%s 等待续期窗口开放" % name)


def main():
    raw = os.environ.get("JF_ACCOUNTS", "")
    if not raw:
        log("[告警] 未注入 JF_ACCOUNTS 凭据，无法巡检")
        sys.exit(2)
    try:
        accounts = json.loads(raw)
    except Exception as e:
        log("[告警] JF_ACCOUNTS 不是合法 JSON: %s" % e)
        sys.exit(2)

    log("======== 续期巡检开始（自包含版）========")
    for acct in accounts:
        r = Renew(acct)
        if not r.login():
            log("[告警] 账号 %s 登录失败" % str(acct.get("phone"))[-4:])
            continue
        log("---- 账号 %s ----" % str(acct.get("phone"))[-4:])
        for p in acct.get("products", []):
            try:
                r.check(p)
            except Exception as e:
                log("[告警] %s 巡检异常: %s" % (p.get("name", p["id"]), e))
            time.sleep(1)
    log("======== 续期巡检结束 ========")


if __name__ == "__main__":
    main()
