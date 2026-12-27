"""HTTP 请求体模型。各路由模块共用。"""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel


class TopicCreate(BaseModel):
    title: str
    source_ref: str = "手动添加"
    body: str = ""
    stage: str = "写"


class TopicUpdate(BaseModel):
    title: str | None = None
    body: str | None = None
    stage: str | None = None
    picked_hook: int | None = None
    hooks: list[str] | None = None
    audit: dict[str, Any] | None = None
    finalize: bool | None = None
    trash: bool | None = None


class LifecycleArchiveReq(BaseModel):
    kind: str  # publish | topic | cut
    id: int
    action: str = "done"  # done | drop


class CutUpdate(BaseModel):
    aspect: str | None = None
    title: str | None = None
    density: str | None = None
    burn_subs: bool | None = None
    hook_idx: list[int] | None = None
    drop_idx: list[int] | None = None
    pause_s: float | None = None
    mode: str | None = None
    shots: list[dict[str, Any]] | None = None
    status: str | None = None
    reset_media: bool = False


class CutImportMediaReq(BaseModel):
    video_path: str = ""
    srt_path: str = ""
    title: str = ""
    mode: str = "rough"


class CutTranscribeReq(BaseModel):
    video_path: str = ""
    lang: str = "zh"
    model: str = ""


class CutRenderReq(BaseModel):
    mode: str = "rough"
    drop_idx: list[int] | None = None
    hook_idx: list[int] | None = None
    pause_s: float | None = None
    burn_subs: bool | None = None
    aspect: str = "keep"


class PlatformCopyPatchReq(BaseModel):
    platform: str
    title: str | None = None
    description: str | None = None
    tags: list[str] | None = None
    save_default_tags: bool = False


class OpenFolderReq(BaseModel):
    path: str


class SaidCreate(BaseModel):
    topic: str = "实战记录"
    text: str
    source: str = "手动录入"


class ClientCreate(BaseModel):
    name: str
    niche: str = "知识IP"
    stage: str = "新线索"
    amount: int = 0
    source: str = "自然流量"
    next_step: str = "待沟通"
    note: str = ""
    platform: str = ""  # 以下四项来自一条评论时填写，用于归因到作品
    work_id: str = ""
    work_title: str = ""
    comment_id: str = ""


class ClientUpdate(BaseModel):
    name: str | None = None
    niche: str | None = None
    stage: str | None = None
    amount: int | None = None
    source: str | None = None
    next_step: str | None = None
    note: str | None = None


class SiteTestReq(BaseModel):
    siteUrl: str = ""
    siteDashApi: str = "/api/admin/dashboard"


class CookiesPathReq(BaseModel):
    path: str = ""


class EpisodeMergeReq(BaseModel):
    work_keys: list[str]


class EpisodeSplitReq(BaseModel):
    work_key: str


class AIRequest(BaseModel):
    topic_id: int | None = None
    title: str = ""
    body: str = ""
    prompt: str = ""
    url: str = ""
    slug: str = "content-ops"
    density: str = "中"


class PlatformActionReq(BaseModel):
    platforms: list[str] | None = None


class PlatformToggleReq(BaseModel):
    disabled: bool


class FeishuTestReq(BaseModel):
    webhook: str = ""


class PackEpisodeReq(BaseModel):
    video_path: str | None = None
    cover_v_path: str | None = None
    cover_h_path: str | None = None
    schedule: str | None = None
    publish_json: dict[str, Any] | None = None


class PublishPlatformReq(BaseModel):
    platform: str


class MarkPublishReq(BaseModel):
    platform: str
    state: str = "published"
    url: str = ""
    detail: str = ""


class ImportProjectReq(BaseModel):
    folder: str


class MoneyCardStateReq(BaseModel):
    id: str
    state: str


class StudioPosEditReq(BaseModel):
    path: list[Any]
    value: Any


class StudioPosAppliedReq(BaseModel):
    key: str


class BenchmarkAccountReq(BaseModel):
    name: str = ""
    platform: str = ""
    url: str = ""
    input: str = ""
    kind: str = "benchmark"
    followers: int = 0


class BenchmarkResolveReq(BaseModel):
    input: str


class BenchmarkTeardownReq(BaseModel):
    title: str
    author: str = ""
    url: str = ""
    transcript: str = ""
    mode: str = ""
    modules: list[str] | None = None
    custom_prompt: str = ""


class AITestReq(BaseModel):
    aiBackend: str | None = None
    aiModel: str | None = None
    apiBaseUrl: str | None = None
    apiKey: str | None = None
    apiModel: str | None = None
    geminiApiKey: str | None = None


class OnboardingCompleteReq(BaseModel):
    platforms: list[str]
    aiBackend: str | None = None
    aiModel: str | None = None
    cutAgentBackend: str | None = None
    cutAgentAllowExec: bool | None = None
    benchmarks: list[dict[str, Any]] | None = None


class LocalizePublishReq(BaseModel):
    platforms: list[str] | None = None
    lang_overrides: dict[str, str] | None = None


class TranslateSrtReq(BaseModel):
    target_lang: str = "en"
    bilingual: bool = False


class DepsInstallReq(BaseModel):
    targets: list[str] | None = None


class CoverGenReq(BaseModel):
    mode: str = "local"
    headline: str = ""
    subtitle: str = ""
    style_hint: str = ""
    frame_ratio: float = 0.28


class BenchmarkUrlReq(BaseModel):
    url: str
    mode: str = ""
    modules: list[str] | None = None
    custom_prompt: str = ""


class ReviewNextTopicsReq(BaseModel):
    title: str
    views: int = 0
    multiple: float = 0.0
    platform: str = "douyin"


class GenerateTitlesReq(BaseModel):
    transcript: str = ""
    angle: str = ""


class PickTitleReq(BaseModel):
    index: int | None = None
    title: str = ""
    cover_text: str = ""


class AutopilotVideoReq(BaseModel):
    video_path: str
    title: str = ""
    burn_subs: bool | None = None
    generate_covers: bool = True
    localize_copy: bool = True


class KbFoldersReq(BaseModel):
    enabled: list[str]


class LifecycleRestoreReq(BaseModel):
    kind: str  # topic | publish
    id: int


class LifecyclePurgeReq(BaseModel):
    kind: str = ""  # topic | publish (ignored when all=True)
    id: int = 0
    all: bool = False


class WorkflowStartReq(BaseModel):
    title: str
    workflow: str = "talk_video"
    script: str = ""


class WorkflowIngestReq(BaseModel):
    video_path: str
    title: str = ""
    workflow: str = ""
    skip_transcribe: bool = False


class WorkflowDecideReq(BaseModel):
    title: str = ""
    title_index: int | None = None
    hook_approved: str = ""
    motion_level: str = ""
    cover_input: str = ""
    edit_engine: str = ""


class WorkflowProduceReq(BaseModel):
    burn_subs: bool | None = None
    generate_covers: bool = True
    localize_copy: bool = True
    edit_engine: str = ""
    output_video_path: str = ""


class WorkflowEditroomSyncReq(BaseModel):
    output_path: str
    generate_covers: bool = True
    localize_copy: bool = True


class WorkflowPreparePublishReq(BaseModel):
    platforms: list[str] | None = None
    resume: bool = True
    await_cover: bool = True
    max_concurrent: int = 5


class PublishBatchReq(BaseModel):
    platforms: list[str] | None = None
    resume: bool = True
    await_cover: bool = True
    max_concurrent: int = 5


class CommitCliPublishReq(BaseModel):
    platform: str
    confirmed: bool = False
    private_status: int = 0


class WorkflowClearReq(BaseModel):
    action: str = "done"


class McpInstallReq(BaseModel):
    target: str = "antigravity"


class InboxAckReq(BaseModel):
    status: str = "done"


class ProactiveScanReq(BaseModel):
    scan_folder: bool = True
    scan_signals: bool = True
    notify: bool = True
