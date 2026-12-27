"""按业务拆开的 HTTP 路由。每个模块提供 register(app, ctx)。"""
from . import accounts, bootstrap, clients, cut, library, lifecycle, positioning, publish, review, sources, system, topics, workflow

# lifecycle 先注册：它向 ctx 提供其他模块要用的流水线函数。
MODULES = (
    lifecycle,
    bootstrap,
    system,
    accounts,
    workflow,
    sources,
    library,
    topics,
    cut,
    publish,
    review,
    clients,
    positioning,
)
