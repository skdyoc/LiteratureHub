"""【模板】复制这个文件来新增一条获取链路(给人和 AI 用)。

做法:
1. 复制成 ``<名称>.py``,改下面的 NAME / LABEL / SUMMARY;
2. 实现 ``fetch()``:把这一篇的 PDF 弄到 ``workdir`` 里,拿到就返回 downloaded;
3. 选一个位置放进去:
   - 内置链路:``lithub/acquire/chains/<名称>.py``(随代码走,打包后要重新构建);
   - 热插拔链路:``<数据根>/extensions/acquire/<名称>.py``(放进去即生效,不用重启;
     数据根在源码运行时是项目目录,打包后是 exe 所在目录)。
4. 打开 ``GET /api/acquire/chains`` 确认它出现、且不在 ``errors`` 里。

硬规则(全文见 ``lithub/acquire/base.py`` 的模块 docstring):
- 不碰数据库、不碰 ``data/library`` —— 校验和入库由框架做;
- 拿不到就如实返回失败状态与原因,绝不伪造成功;
- **启用 / 禁用一律做成开关,由用户决定**:凡会影响行为的取舍(用哪个来源、读不读
  环境代理、超时重试……)都声明成下面的 ``SWITCHES``,用 ``ctx.option(短名)`` 读。
  没声明的读不到(KeyError),所以它必然会出现在 app 的「设置」窗口里。
  默认值保持原有行为;不要因为「不推荐」就在代码里默认关掉某个能力,把后果写进 hint;
- 批次状态放 ``ctx.slot(self.NAME)``,不要写进 ``self``(链路实例是全局单例);
- 每次外部调用记一行:``ctx.db.record_api_call(服务名, paper_id, 用途)``。

本文件名以下划线开头,所以不会被注册,照抄着改即可。
"""
from pathlib import Path

# 热插拔文件不在包里,所以这里用绝对导入;放在 chains/ 下同样适用。
from lithub.acquire.base import AcquireChain, DOWNLOADED, NO_PDF, Switch


class Chain(AcquireChain):
    # NAME:稳定 id,^[a-z][a-z0-9_]*$,必须唯一(出现在配置和页面记忆里)
    NAME = "my_chain"
    LABEL = "我的链路"
    SUMMARY = "一句话说明:它从哪里取 PDF、需要什么条件"
    NEEDS_BROWSER = False        # 需要浏览器就设 True(只影响界面提示)
    # EXECUTION = "framework":框架逐篇调用下面的 fetch()。整批语义复杂到需要自己
    # 跑整个批次的(像 CDP 的任务面板),才用 EXECUTION = "chain" 并实现 run_batch()。

    # 这条链路的开关:声明了就会出现在页面「设置」窗口的「我的链路」分组里,链路里用
    # ctx.option("example") 读(短名默认取键的最后一段)。key 是完整的配置键(存进
    # config/config.local.json)。origin 写清默认值的来历,不要把数值写进去(界面会
    # 另外显示算出来的默认值);来历的说法见 lithub/settings.py 开头的 docstring。
    SWITCHES = (
        Switch("acquire.options.my_chain.example", "示例开关(照抄后改掉)", False,
               group="我的链路", hint="开了会……;关了会……", origin="新加的可选项"),
    )

    def configured(self, cfg):
        """(是否可用, 说明)。不可用时写清楚缺什么、怎么补 —— 界面原样显示,
        框架也会拒绝启动这条链路(501),不让它假装成功。"""
        # 例如:密钥文件不在就 return False, "缺少 secrets/xxx.txt:..."
        return True, ""

    def open_batch(self, ctx):
        """整批开始前调用一次。会话、下载器这类整批共享的东西放
        ctx.slot(self.NAME),不要放 self —— 同一条链路可能同时在跑两个批次。"""
        pass

    def close_batch(self, ctx):
        """整批结束后调用一次(不论成败)。open_batch 里拿到的资源在这里释放;
        用 ensure_proxy 拿的代理,就在这里 release_proxy。"""
        pass

    def fetch(self, paper, workdir: Path, ctx) -> dict:
        """把 paper 这一篇的 PDF 弄到 workdir 里。

        paper 是 papers 表的一行(至少有 id / doi / title)。
        拿到了:  {"status": DOWNLOADED, "pdf_path": "<workdir 里的文件>", "via": "<来源>"}
        没拿到:  {"status": NO_PDF 或 "no_access" / "not_configured" / "error",
                   "reason": "<给用户看的原因>"}
        """
        doi = (paper.get("doi") or "").strip()
        pid = int(paper["id"])
        # 每次外部调用记一行账(服务名自定,如 "my_service")
        # ctx.db.record_api_call("my_service", pid, "download")
        #
        # 开关:读用户在页面「设置」里定的值(没在 SWITCHES 里声明的名字会抛 KeyError)
        # if ctx.option("example"):
        #     ...
        #
        # 发请求的写法(读不读环境代理应当是一个开关,交用户决定;下面是不读的写法):
        #   import requests
        #   sess = requests.Session(); sess.trust_env = False
        #   with sess.get(url, timeout=(15, 120), stream=True) as r:
        #       ...只在前几 KB 以 b"%PDF" 开头时才落盘...
        #
        # 两次请求之间检查 ctx.cancelled(),服务关闭时尽快返回。
        _ = doi, workdir
        return {"status": NO_PDF, "reason": "模板链路不下载任何东西"}
