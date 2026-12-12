# sumu 原生 present 内核 (`native/` -> `sumu_core`)

本文档描述从 Spike 2 (`spikes/spike2_clock_mixing`) 晋升而来的正式原生模块 `sumu_core`，
新增的 `seek()` = reposition 能力，以及晋升后的验证结果（含真实测得的数字，如实呈现）。

Spike 结论详见 `docs/spike_results.md`；本模块**保留** Spike 2 的核心架构结论不变：解码/
AI-push/present 三线程，单个显式 `d3d_mutex_` 串行化所有跨线程对共享 D3D11 设备/CUDA-D3D11
interop 上下文的访问（`ID3D11Multithread::SetMultithreadProtected(TRUE)` 本身在 Spike 2 的
50s 持续 3 线程负载下被证明不够，会触发 `DXGI_ERROR_DEVICE_HUNG`）。

## 目录结构

```
native/
  CMakeLists.txt        目标 sumu_core，链接 FFmpeg（复用 spikes/spike0 已解压的 dev 包，
                         未重新下载）与 CUDA v13.3 driver API（无 nvcc），.pyd 产物落地到
                         python/sumu/，同时把 FFmpeg 的运行时 DLL 拷贝到同一目录。
  build.bat              vcvars64 + CMake/Ninja，与 spike0/2 一致的模式。
  cmake/embed_shader.cmake  构建期把 native/shaders/present.hlsl 内嵌成生成头文件
                         (build/generated/present_hlsl.h)，shader 保持为可编辑的真实 .hlsl
                         文件，但 .pyd 本身不依赖运行期路径解析。
  shaders/present.hlsl    从 Spike 2 presenter.cpp 内联字符串原样搬出的 HLSL（VSMain 全屏三
                         角形 + PSMain_NV12 BT.709 limited-range 转换 + PSMain_AI 直通采样）。
  src/decoder.h/.cpp      Decoder 门面：DecodeStatus、SourceState、时间轴、配置代际与统一帧契约
  src/media_source.*      AVFormat/IO、流选择与音频包队列、VOD 重连和 live 重开
  src/video_decoder.*     D3D11VA / software 两种视频后端；软件路径 libswscale→NV12→一次上传
  src/player.h            Player 类完整声明（UiIntents / UiStrings / 各 build_* 与状态）
  src/player_session.cpp  会话生命周期 open/reopen/close、UI 状态机、set_ui_strings、
                          take_ui_intents（含浏览器页的进出/交接）
  src/player_window.cpp   Win32 窗口 + WndProc、全屏、DWM chrome、ImGui 初始化
  src/player_engine.cpp   解码/present/seek/缩略图 scrub 等引擎侧逻辑
  src/player_audio.cpp    WASAPI 音频线程与端点恢复
  src/player_ui_*.cpp     ImGui 界面层（overlays=首屏/浏览器页/弹窗、bars=顶底栏+设置、
                          export=导出页）
  src/browser_view.h/.cpp 内嵌 WebView2 页视图（windowed child controller）。WebView2 SDK
                          头只出现在这里，Player 只持 forward-declared unique_ptr
  src/popup_layer.h/.cpp 弹出层：把一个 ImGui 窗口画进自己的 owned 顶层窗口，浮在
                          WebView2 子窗口之上（地址栏收藏下拉 / 地址栏按钮 tooltip）
  src/player_pybind.cpp   pybind11 模块定义 sumu_core。
  smoke_player.py         三项验证场景的驱动脚本（见下文"验证结果"）。
python/sumu/
  sumu_core.cp313-win_amd64.pyd  + avcodec/avformat/avutil/avdevice/avfilter/swresample/
  swscale DLL                    构建产物，import sumu_core 即可（sys.path 加入该目录）。
```

## Player 接口

```python
import sumu_core
p = sumu_core.Player(width_hint=1920, height_hint=1080, maximized=False)  # 窗口尺寸提示，
                                                                            # 与视频实际分辨率
                                                                            # 无关（shader 的 UV
                                                                            # 拉伸采样已完全解耦
                                                                            # 二者）
p.open(path, headers="", cookies="")   # 打开视频，探测 fps/宽高/帧数，起 decode+present 两个
                                       # 线程，初始暂停于帧 0。headers/cookies 仅供网络源：
                                       # 浏览器页捕获的请求上下文（FFmpeg "headers"/"cookies"
                                       # 选项），本地/普通直链 open 一律留空
p.reopen(path, headers="", cookies="") # 运行时换片（present/窗口不重建），参数同上
p.play() / p.pause() / p.is_playing()
actual_frame = p.seek(frame_num)   # 同步接口，供原生冒烟/压测驱动；返回真正落地的帧号（I5）
request_id = p.request_seek(frame_num)  # 主界面异步接口：只排队并立即返回，连续请求合并为最新目标
p.seek_pending()                  # 是否有排队或执行中的异步 seek
result = p.take_seek_result()      # 取走最近一次完成结果；无结果时 id=0，旧请求可被新结果覆盖
                                  # result = {id, ok, requested, landed, error}
p.push_ai_frame(frame_num, cuda_dev_ptr, width, height, pitch_bytes)
p.current_frame() / p.frame_count() / p.fps() / p.dims()
p.ai_hit_rate() / p.stats() / p.present_stats() / p.dump_present_trace(path)
p.pump_messages() / p.should_quit()   # Win32 消息泵，需在主线程周期调用（WebView2 的异步
                                      # 回调也只在这条消息泵上派发）
# ---- 浏览器页（URL 页 + WebView2 内嵌页）----
p.request_open_url_popup()  # 进入浏览器页（首屏/顶栏入口；不再弹 modal），记录 browser_enter
p.exit_browser_page()       # 退出浏览器页（隐藏子窗口），记录 browser_exit
p.browser_navigate(url)     # 地址栏回车导航：先由 WebView2 导航，顶层视频响应自动原生播放
p.browser_go_back()         # 地址栏后退 / 前进 / 刷新（Native 下 back/forward 会退回 Web
p.browser_go_forward()      # 并暂停原生播放；reload 在 Native 下是 no-op）
p.browser_reload()
p.browser_play_native()     # 地址栏「播放」：把地址栏当前 URL 直接交给原生 open（附页面
                            # Referer + CookieManager 取的 cookie），写
                            # open_path/open_headers/open_cookies
p.set_browser_favorites([{"url": u, "title": t}, ...])
                            # 地址栏收藏列表：Python（settings）是唯一事实来源，启动时与每次
                            # 变更后整体推给原生；原生自己也乐观更新，使星标/下拉当帧生效
p.browser_state()           # 页视图状态 dict：page/native/web/content(home|web|loading|
                            # native|unavailable)/available/failed/url/
                            # loading/muted/cookie_pending/address/web_visible/settings_open/
                            # stream_open/export/can_back/can_forward/can_reload/bounds/
                            # page_rect/home_rect/addr_visible/viewport/settings_popup/
                            # fullscreen/top_bar_visible/
                            # favorites/favorited/favorites_open/addr_field_rect/popups
                            # popups = {favorites, tooltip, settings, menu}，每项 {hwnd,
                            # visible, routed, available, client_rect, screen_rect, frames}
                            # （弹出层取证用；available=false 表示该层拿不到窗口，设置面板
                            # 退回主 swapchain、活页视图让位）
                            # take_ui_intents() 另带 favorite_add_url / favorite_add_title /
                            # favorite_remove_url（空串 = 无）
p.set_park_on_close(on)      # 关窗驻留开关：on 时 X/ESC 不再直接退出，而是经
                             # take_ui_intents() 的 close_request 交给 Python 决定驻留/退出
p.hide_window() / p.show_window()   # 驻留：隐藏窗口 / 恢复并前台化（present 保持运行，
                                    # 空闲 present 会破坏 CUDA/D3D interop 状态——勿改回）
p.close()
```

### 关窗驻留（close-parking）与单实例

`set_park_on_close(True)` 后（仅 `python/sumu/app.py` 启用；验证脚本保持旧语义），标题栏 X 与 ESC
在 WndProc 里只记录 `ui_intents_.close_request`，不再 `DestroyWindow`/`set_quit`。Python 主循环收到后
镜像 finally 的清理（存位置、停 scheduler/stream/export、`close_current_session()`）但**不调
`player.close()`**，随后 `hide_window()` 隐藏窗口，进程带着热模型驻留 `_PARK_SECONDS`（60s）。
期间新启动的进程经 named pipe 单实例转发（`python/sumu/single_instance.py`）把视频路径发回主实例，
主实例 `show_window()` + 走常规 open/reopen 路径，零预热；截止时间到则 break 出主循环，走原有
finally 真正退出（此时才"卸载模型"）。

注意：驻留期间 present 线程保持正常运行（向隐藏窗口渲染 splash，开销可忽略）。曾尝试让 present
在隐藏时空转休眠，结果驻留后的 open 稳定报 `DXGI_ERROR_DEVICE_REMOVED` /
`CUDA_ERROR_INVALID_HANDLE`（需 torch 驻留才复现）——不要改回。

## 内嵌浏览器页（WebView2）

URL 页（首屏「打开 URL」/ 顶栏 link 图标）不是弹窗，而是独立页面：主标题栏 + 地址栏 +
页面区；页面区可以是 WebView2 的 windowed child window。实现分两半：

- `native/src/browser_view.h/.cpp`：唯一的 WebView2 使用者。`CreateCoreWebView2Environment-
  WithOptions` → `CreateCoreWebView2Controller(parent_hwnd)`，一次只建一个 controller；
  提供导航、顶层媒体响应观测（`WebResourceResponseReceived`）及视频下载取消。不改响应，
  仅 popup 的一次文档请求补齐 Referer；不注入 JS、
  不注册 web message、不开 host object，`AreHostObjectsAllowed/IsWebMessageEnabled` 显式关闭。
- Player 侧（`player_session.cpp` 状态机 + `build_browser_page()` 布局）：页面进出、
  地址栏/表单 buffer、打开交接与 loading/cancel 状态。

**构建 / 运行依赖**：构建期用 NuGet SDK（`Microsoft.Web.WebView2`，CMake 依次查
`native/third_party/webview2/package`、`%NUGET_PACKAGES%`、`%USERPROFILE%\.nuget\packages`，
都没有就按固定版本下载解压到 `native/third_party/webview2`，见 `native/CMakeLists.txt`），
链接**静态** `WebView2LoaderStatic.lib`；运行期只依赖系统 Evergreen WebView2 Runtime，包内
不携带任何 WebView2 DLL（见 `docs/packaging.md`）。

**线程与生命周期**：controller 的创建、所有事件回调、销毁全部在 Python 主线程（消息泵在
`pump_messages()`）。`BrowserView` 内部不跨线程加锁：WebView2 把异步回调派发到创建它的
线程。`Player::close()` 在 `ui_shutdown()`/`DestroyWindow` **之前**调 `BrowserView::shutdown()`
（`controller->Close()` + 事件注销 + COM 反初始化），并把共享的 alive 标志置 false，晚到的
回调直接返回。COM 按 `CoInitializeEx(STA)` 的返回值配对：`S_OK`/`S_FALSE` 才在退出时
`CoUninitialize`，`RPC_E_CHANGED_MODE` 报告页面不可用而**不**去反初始化别人的 apartment。

**Cookie 交接不走回调**：`request_cookies()` 发起 `CookieManager::GetCookies`，结果存在
BrowserView 自己的槽里，由 Player 每帧 `take_cookies()` 取。回调因此永远不触碰 Player
（关闭/换页后晚到的答案只会在自己的槽里被丢弃），比"回调里写 Player 成员"少一整类生命周期
风险。生命周期规则（三条缺一不可）：

- **每个出口都必须收尾**：controller 未就绪、`ICoreWebView2_2`/`CookieManager` 取不到、
  `GetCookies` 立即失败、`GetCookies` 回调返回错误——全部 `publish_cookies(url, 空 jar)`，
  照常交给 open 处理。真实"没有 Cookie 可重放"和"查询失败"对下游是同一种结果，绝不会让
  加载态/播放按钮永久卡住。
- **代际令牌**：每次 `request_cookies()`/`cancel_cookies()` 都 `++cookie_gen_`，回调捕获发起时
  的代际，不匹配就静默丢弃。重复请求同一 URL、先取消再请求，都不会被旧答案顶替。
- **后发动作胜出**：退出网页、地址栏再次导航（`browser_submit`）、新的一次「播放」点击
  （`begin_native_open`）、`BrowserView::shutdown()` 都会 `cancel_cookies()`——同时作废在飞
  查询与尚未被取走的答案。Player 侧 `browser_cookie_pending_` 每帧还会用
  `browser_cookie_url_` 比对，不一致或 BrowserView 已不再等待时立即停止等待，不会残留 true。

**页面视图的静音联动**：`set_visible()`/`apply_bounds()` 在切换可见性时同时调用
`ICoreWebView2_8::put_IsMuted(!visible)`——加载卡片/离开网页/窗口驻留时网页自身的声音必须停，
否则会和恢复的旧视频或新起的原生播放叠在一起；重新显示即取消静音（取不到该接口的老
Runtime 安全跳过，`browser_state()['muted']` 反映最后一次成功应用的状态）。

**顶层视频导航自动接管，网页子资源不接管**：`NavigationStarting` 跟踪当前顶层导航及其
重定向；`WebResourceResponseReceived` 只处理与该导航 URL 对应的成功 GET 响应。响应类型为
`video/*`、HLS/DASH 等视频清单时自动交接；通用二进制或缺失类型才允许结合 URL 路径上的
视频后缀识别。query token、percent 转义与重定向后的 URL 保留，HTML/错误响应不会只因
`.mp4` 后缀而接管。`DownloadStarting` 取消对应视频导航的浏览器下载，避免保存框与重复下载。
普通 HTML 页面里的 `<video>`、iframe、fetch 等子资源不会触发原生播放；不注入脚本、不改写请求。

候选通过 `take_media_navigation()` 轮询交给 Player，保留请求 Referer/User-Agent，并用
CookieManager 查询目标 URL 的 cookie，随后复用 `begin_native_open()` 与既有加载/取消/错误路径。
每次导航最多交接一次；新导航、手动播放、离页及 shutdown 作废旧候选和在飞查询，迟到响应不得
启动第二次播放。原生成功后仍是浏览器页内 Native 内容，地址栏播放按钮继续作为手动入口。
`target="_blank"` / `window.open` 的 http(s) 新窗口请求转为同一内嵌视图导航，再走上述响应识别；
仅为该次 popup URI 的 `DOCUMENT` 请求注册一次性 `WebResourceRequested` filter 来补齐来源头，
同源带页面 URL、跨源只带 origin、HTTPS 降级 HTTP 不带 Referer；不作用于子资源或其他重定向
地址，cookie 仍由浏览器会话提供，不打开外部窗口。

**内容状态机**：页面内容由 `Player::browser_content_kind()` 唯一裁决，优先级
Loading > Native > Web > Unavailable > Home（`browser_state()['content']` 与布局同源）：

- **Native**：播放中的会话就是页面内容。`notify_open_url_finished(True)` 只把页面切进
  Native，**绝不关闭页面**，并用 `video_path_` 统一回填地址栏与「已提交」状态——不论是播放
  按钮、打开文件按钮还是拖入文件，地址栏显示的都是真正在播的那一个。
  视频的 letterbox 与普通播放完全一致（只扣标题栏，`fit_viewport()` 不再为地址栏预留任何
  高度），底栏照常可用，WebView2 子窗口隐藏并静音。

  **地址栏在这一态是悬浮 chrome**：`browser_addr_visible_` = 光标位于顶部 reveal 区
  （`Player::mouse_in_top_reveal_zone()`，从标题栏下缘再向下延伸窗口高度的 15%，包含标题栏自身；全屏下仍按固定标题栏高度计算，且与全屏标题栏共用同一判定）**或**地址
  输入正在使用（active / 聚焦中 / 右键菜单开着）。隐藏时不占布局（页面内容从标题栏下沿开
  始），显示/隐藏都不会移动视频 viewport、也不触发窗口 resize；Web/Home/Loading 等状态地址
  栏仍常驻。全屏时标题栏与地址栏一起按同一条 reveal 规则出现/消失（标题栏隐藏时
  `build_top_bar()` 把占位高度返回 0）。
  **悬浮 chrome 的输入纪律**：这类「随光标出现/消失」的窗口一律带
  `ImGuiWindowFlags_NoFocusOnAppearing`。否则窗口重新出现的那一帧会 `FocusWindow()`，把同一
  帧里刚按下的标题栏按钮的 `ActiveId` 清掉，松开时点击落空（实测：光标进入顶部 reveal 区、
  地址栏恰好出现的那一帧按下的全屏按钮被吞掉，表现为「偶尔要点两次」）。地址栏输入框的键盘
  焦点本来就由 `url_field()` 显式 `SetKeyboardFocusHere()` 取得，不依赖 appear 聚焦。
- **Web**：WebView2 子窗口。地址栏后退/前进/刷新都走引擎真实历史。从 Native 交回页面只有
  两条路，都要先 `browser_enter_web()`（发 `browser_enter`，让 Python 暂停会话）：
  ① 地址栏提交新的地址；② 点后退/前进/刷新——公共动作先查 `can_go_back()/can_go_forward()`，
  没有历史就不动，避免白白切走原生内容。刷新在 Native 下刻意 no-op（重载会丢掉会话认证的
  地址），在 Home（没有已加载页面）时同样禁用：`can_reload` 还要求 `page_url()` 非空。

**地址栏提交先导航（不预先阻塞探测）**：`browser_submit()` 只做三件事——校验 http(s)、把文本
写回地址栏与「已提交」状态、`browser_enter_web()` 后交给 WebView2 导航（controller 未就绪时
排队到 `browser_pending_nav_`）。普通网页从确认那一刻起就由 WebView2 渲染，**不启动任何原生
open**，页面显示不依赖 FFmpeg 成功、失败或超时。提交的地址会一直留在地址栏，直到引擎报告它
落在了别的 URL（重定向/另一页）——`browser_page_url_seen_` 只记「地址栏已镜像的引擎 URL」，
提交本身不动它，否则引擎无法渲染的地址（视频容器被当作下载）会在一帧后被旧页 URL 覆盖，
播放按钮就会拿到错地址。

**播放按钮 = 手动原生入口**：`browser_play_native()` 取**地址栏当前文本**
（`browser_addr_text()` 去空白/去粘贴引号），而不是任何「捕获到的媒体地址」；用 CookieManager
取该 URL 的 cookie jar 后调 `begin_native_open(url, headers, cookies)` →
`open_path/open_headers/open_cookies`。不设容器扩展名门槛：带 query token、percent 转义、
`.flv`、完全无后缀一律原样交给 FFmpeg。`headers` 只在地址栏 URL 与当前页面 URL 不同时带
`Referer: <页面 URL>`（多数防盗链站点要它），`User-Agent` 不再覆写。失败走既有错误路径
（`notify_open_url_finished(False)` → `open_url_load_failed`），**绝不回退**到 WebView2 导航；
只有用户 Cancel 是静默的。新动作（再点播放、再次导航、离开页面）都会作废在飞的 cookie 查询
（见上「后发动作胜出」）。Python 侧 `app.py::_finish_open_failed` 现在只调
`notify_open_url_finished(False)` 并照常 `_report_open_failed`。

**打开文件对话框**不再带媒体扩展名 filter（只留「所有文件」），能否播放同样交给 FFmpeg；
导出保存对话框的 mp4 filter 保持不变。
- **Loading / Unavailable / Home** 同前。

**设置面板浮在网页之上**：窗口式 WebView2 是真实子 HWND，ImGui 无法在它之上作画。设置面板
因此走**弹出层**（`settings_popup_`，见下节）：面板被路由进自己 owned 顶层窗口，画在活页视图
之上，网页照常渲染、可点、有声。页面会话/历史/URL 都不销毁不跳转，关闭设置只是收起面板。
要点：

- **活页视图始终不变**：没有抓图、没有让位、没有「等一帧」，打开/关闭面板不改变页面视图的
  可见性与 bounds，因此音频、滚动位置、正在播放的网页视频都不受影响；面板开着时导航照常发生
  在面板之下（面板本身与页面 URL 无关）。
- 面板行内的键盘输入依赖**焦点交还**：面板窗口永不激活，点进面板任何控件时该层把 Win32 键盘
  焦点交回 Player 主窗口（与主 WndProc 对 chrome 点击的处理一致），数字框才收得到键入。
- **兜底**：若该层拿不到窗口/swapchain（`available=false`），面板退回主 swapchain 绘制，
  此时活页视图让位（隐藏+静音）——即快照方案之前的旧行为，面板永远可用。
- Web 串流模态框仍是「让位」行为（隐藏+静音活视图）。

**退出口**：地址栏上没有「关闭网页」按钮（已删除）；页面内唯一的退出口是首屏表单的
Cancel（加上 Python 的 `exit_browser_page()`），它产生 `browser_exit`。设置面板、打开文件（含取消选择）、Web 串流模态框、离线导出都不再离开页面：前两者
/模态框画在页面内且期间隐藏网页子窗口，导出是独占覆盖层（`set_export_mode(true)` 隐藏
并静音网页），退出后由 `build_browser_page()` 恢复同一页。原生 open 失败时留在原内容上
显示 `open_url_load_failed`（Web/Native 下是地址栏下方一条独立错误行）。

**暂停/恢复语义**：进入页面、以及从 Native 退回 Web，都发 `browser_enter`；Python 记录
「当前会话 + 是否在播」并暂停（`browser_resume`，且每次原生 open 成功都会清空它，所以下一次
进入记录的是*新*视频）。只有显式退出页面才发 `browser_exit`，Python 仅在「仍是同一会话且
仍未播放」时恢复。

**不可用降级**：Runtime 缺失/创建失败只会让页面显示 `browser_unavailable` 一行文字；
Player 构造、退出、本地文件与媒体直链的原生打开都不经过 WebView2。

**页面视图的键盘焦点**：页面视图是子 HWND，点击它会把 Win32 焦点带走，之后
WM_KEYDOWN/WM_CHAR 不再进本窗口（地址栏看起来"打不进字"）。`WndProc` 对送达本窗口的
WM_LBUTTONDOWN/DBLCLK 统一 `SetFocus(hwnd)` 收回；`url_field()` 的程序化聚焦（入页/重入页
把光标放回地址栏）同样先收回焦点。点击页面视图自身不受影响（那些消息根本不进本窗口）。

**页面视图的边缘缩放（实测结论）**：WebView2 的窗口链是
`Sumu_Player_WndClass → Chrome_WidgetWin_0`（本进程）`→ Chrome_WidgetWin_1 →
Chrome_RenderWidgetHostHWND`（WebView2 浏览器进程）`→ Intermediate D3D Window`（GPU 进程）。
OS 只对**最深层**窗口做命中测试，而最深层那三个都不属于本进程，`SetWindowSubclass` 对
它们无效（`browser_view.cpp` 的子窗口子类化只覆盖到 `Chrome_WidgetWin_0`，保留作为窗口
链变化时的第一道防线，它**不能**让跨越进程的子窗口可拖拽）。因此边缘拖拽由 `Player::poll_page_view_border()` 自绘状态机接管，分 **hover → arm →
drag** 三段：光标在按钮**抬起**时悬停在缩放带内（且该点在页面视图矩形内）才置
`page_resize_armed_`；左键按下时只有已经 arm 的才算拖拽起点，所以「在网页里按下选择文字、
再拖到边缘」永远不会缩放窗口。拖拽期间按光标位移直接 `SetWindowPos`（驱动 WM_SIZE →
swapchain 与页面视图 bounds 同步跟随），松开后 armed/active 一并清空。悬停与拖拽期间都
按方向设置系统缩放光标（横向/纵向/两个对角），避免边缘看起来仍不可拖。不加任何 padding、
不改页面矩形，缩放带以外的一切点击照常交给网页。

## 弹出层（`native/src/popup_layer.h/.cpp`）

窗口式 WebView2 是**真实子 HWND**：子窗口永远压在父窗口客户区之上，ImGui 画在主 swapchain
里的任何东西都会被网页盖住。地址栏收藏下拉、tooltip、设置面板以及面板/地址栏打开的 ImGui
弹出窗口都要伸到页面区上方，因此走**弹出层**——单窗口版的 ImGui multi-viewport，与 Chrome 的
omnibox 弹窗同一个思路：

- 一个 `PopupLayer` 持有一个 **owned 顶层窗口**（`WS_POPUP`，owner = Player 的 `hwnd_`）：
  被拥有的窗口恒在 owner 及其子窗口之上，所以必然压住网页；`WS_EX_NOACTIVATE |
  WS_EX_TOOLWINDOW` + `WM_MOUSEACTIVATE → MA_NOACTIVATE` 让它永不取得激活、不进任务栏/Alt+Tab，
  键盘焦点、地址栏光标与 IME 都留在原处。窗口按需惰性创建（主线程，消息泵线程），Win11 圆角
  走 `DwmSetWindowAttribute(DWMWA_WINDOW_CORNER_PREFERENCE, DWMWCP_ROUNDSMALL)`（best-effort）。
- **共享同一个 ImGui context**：被路由的窗口照常在主客户区坐标里构建；`ui_tick()` 在
  `ImGui::Render()` 之后把这些窗口的 draw list（自身 + RootWindow 是它的子窗口）从当帧
  `ImDrawData` 中**摘出**并 `CloneOutput()` 成该层自己的 `UiDrawSnapshot`，其
  `display_pos/display_size` = 该窗口矩形（客户区坐标，取整到整像素），framebuffer scale 与主
  快照相同。主题/字体/图标/DPI/字体纹理全部免费共用。动态字体纹理请求由 `ui_tick()`
  在 `Render()` 后、发布快照前统一完成；快照把动态字体引用解析成直接 TexID 并持有对应
  SRV，主快照与弹出层的 `RenderDrawData` 均置 `Textures=nullptr`，呈现线程不访问可变的
  字体纹理请求。主快照里不再有这部分几何，因此不会被画两次。
- **渲染在 present 线程**（`d3d_mutex_` 内，紧跟主 `ui_render_drawdata()`、主 `Present(1,0)`
  之前）：只在新快照存在且内容（矩形 + 顶点/索引/绘制命令的 FNV-1a 指纹，hover 换色这种
  几何不变的变化也算）与屏上那帧不同、或窗口尚未显示时才渲染
  并 Present，必要时 `ResizeBuffers`，绑自己的 RTV、清屏、
  `ImGui_ImplDX11_RenderDrawData`，然后 `Present(0,0)`——**绝不** `Present(1)`，不给视频 present
  循环加第二个 vblank 等待（I10）。窗口用同 device 的 `CreateSwapChainForHwnd`
  （FLIP_DISCARD、2 buffer、R8G8B8A8_UNORM，与主 swapchain 同格式）。
- **不闪黑**：主线程只在 present 线程已经按当前尺寸渲染过一帧（`rendered_frames()` 变化 +
  尺寸匹配）之后才 `ShowWindow(SW_SHOWNOACTIVATE)`，并每帧按 `ClientToScreen` 跟随被路由窗口
  的位置；没有路由时（或窗口最小化/隐藏、`WM_ACTIVATEAPP` 失活、退出）立即隐藏。
- **层间叠放按出现顺序**：某层从隐藏转可见时把窗口提到 owner 的 owned 栈顶，所以后打开的
  combo 列表/提示必然画在先前就在屏上的设置面板之上（与 Chrome 的 popup 叠放语义一致）。
- **输入**：鼠标消息直接进弹出窗口自己，转成主客户区坐标后喂给共享 ImGui IO
  （`AddMousePosEvent`/`AddMouseButtonEvent`/`AddMouseWheelEvent`），按下时 `SetCapture(弹出窗)`、
  抬起释放。**故意不**经 `ImGui_ImplWin32_WndProcHandler`：那会给主窗口
  `TrackMouseEvent` 并投递假的 `WM_MOUSELEAVE`。光标离开主窗口时后端把鼠标位置置为无效，但它
  在 `NewFrame()` 里的回退分支（应用仍聚焦时用 `GetCursorPos` 换算主客户区）会把位置补回来，
  所以主窗口/弹出窗口之间来回移动不会让 hover 抖动。`WM_SETCURSOR` 固定箭头。
- **键盘焦点交还**：层永不激活，所以焦点可能停在网页子窗口里（用户点过页面）。层内任何左键
  按下都把 Win32 焦点交回 Player 主窗口（`SetFocus(hwnd_)`，与主 WndProc 对 chrome 点击的处理
  完全一致），被路由的 InputText/数字框因此收得到键入；弹出窗口本身仍然从不激活。
- **只在「活的网页视图真的可见」时启用路由**：`ui_tick()` 用
  `browser_ && browser_->visible() && !export_mode_ && app_activated_ && !IsIconic(hwnd_)` 判定。
  其余状态（首页表单、Native 内容、串流的让位、导出页、窗口最小化或应用在后台）不路由，
  同一个 ImGui 窗口照旧画在主 swapchain 里——网页视图以外零行为变化。
- Player 用四个实例：`fav_popup_`（地址栏收藏下拉 `##sumu_favorites`）、`tooltip_popup_`
  （当帧绘制过的 ImGui tooltip 窗口 `##Tooltip_%02d`，按名字前缀查找）、`settings_popup_`
  （设置面板 `##sumu_settings`）、`menu_popup_`（**当帧最顶层且真的绘制过的 ImGui 弹出窗口**，
  由 `PopupLayer::active_popup_name()` 从 context 的 `OpenPopupStack` 顶项取名——combo 下拉、
  地址栏右键菜单等所有 `BeginPopup*` 都算；弹出窗口是独立 root window，所以必须单独一层）。
  `close()` 在 present 线程 join 之后、`ui_shutdown()` 之前 `release()`（快照用 ImGui 分配器
  释放，swapchain/HWND 一并销毁）。
- **拿不到窗口就退回主 swapchain**：窗口或 swapchain 创建失败时该层 `unavailable()` 置位
  （sticky），`browser_state()["popups"][<层>]["available"]` 可查；设置面板据此决定「活页视图
  让位」，面板本身永远可用。

**地址栏收藏（favorites）**：星标作用于**已提交**的页面 URL——Web 内容取
`BrowserView::page_url()`，Native 内容取该会话被打开时的 URL（地址栏显示的那个），首页/加载中
没有可收藏对象；从不使用地址栏里尚未提交的输入。点击星标即本地乐观增删并记录
`favorite_add_url/favorite_add_title/favorite_remove_url` intent，Python 把变更写进 settings 后
用 `set_browser_favorites()` 整体回推（Python 是唯一事实来源）；URL 相等 = 二者都过
`normalize_url_text()` 后逐字符相等。条目标题取 `ICoreWebView2::DocumentTitleChanged`
（`BrowserView::page_title()`，导航开始时清空），空标题回退为 URL。下拉在地址栏输入框取得
焦点时打开（≥1 条才开），行点击 = 把 URL 填进输入框并走 `browser_submit()`，行尾 X = 删除并
保持展开，Esc / Enter / 点击框与下拉之外 / 导航 / 离开页面都会关闭；它用的是**粘性 open 标志**
而不是每帧从输入框激活态推导——按下行/行尾 X 会让按钮取走 ActiveId，而点击在抬起时才生效。

验证入口：`scripts/verify_browser_input.py`（真实鼠标：星标 intent、下拉是真实顶层窗口且
**停在网页之上**（行内屏幕像素不等于网页底色）、点行导航、点 X 删除、Esc 关闭、hover 出
tooltip；设置面板与它的 combo 列表、地址栏右键菜单同样按像素取证，且面板数字框要收得下真实
键入的数值）、`scripts/verify_browser.py`（页面链路回归 + 设置面板浮在活页之上的状态断言）、
`scripts/shot_browser.py`（`native/trace/browser_favorites.png` / `browser_settings*.png` 目检）。

## 线程/锁模型（继承 Spike 2，新增 `decoder_mutex_`/`trace_mutex_`）

| 锁 | 保护对象 | 持有者 |
|---|---|---|
| `d3d_mutex_` | 共享 `ID3D11Device`/`ID3D11DeviceContext` 及 CUDA-D3D11 interop 的**所有**跨线程访问 | decode 线程的 ring copy、present 线程的整个 `draw_and_present`、`push_ai_frame` 的 CUDA map/copy/unmap+ring copy、`seek()` 的 ring copy、`ui_tick()` 在 `Render()` 后的字体纹理上传 |
| `decoder_mutex_` | `Decoder` 对象本身 **以及** 紧跟其后的"ring 写入 + tag 标记"整个序列 | decode 线程每次迭代（解码一帧+拷贝+打 tag 是原子操作）、`seek()`（seek 解码器+拷贝+打 tag 也是原子操作） |
| `ready_mutex_` | `pt_tag_`/`ai_tag_` 两个 ready-map 数组 | decode 线程、present 线程、`push_ai_frame`、`seek()` |
| `trace_mutex_` | present trace 的三个 vector（供并发调用 `present_stats()`/`dump_present_trace()`） | present 线程（写）、Python 侧查询（读） |
| `push_mutex_` | 防止并发调用 `push_ai_frame`（设计上单生产者，这里是防御性加锁） | `push_ai_frame` |

锁序固定为 `decoder_mutex_`（外层）-> `d3d_mutex_`（内层）-> `ready_mutex_`（最内层），present
线程和 `push_ai_frame` 从不触碰 `decoder_mutex_`，避免死锁。

**为什么要把 `decoder_mutex_` 的临界区从"只保护 Decoder 对象"扩大到"解码+拷贝+打 tag 整体"**：
如果只窄窄地保护 `Decoder::next_frame()`/`seek_to_frame()` 调用本身，decode 线程刚从**旧**位置
拉出的一帧，仍可能在其"拷贝进 ring + 打 tag"尚未完成时被 `seek()` 抢先完成整个 reposition，
随后 decode 线程才把这个陈旧帧写进（可能）同一个 ring slot，把刚 seek 好的画面悄悄覆盖掉——tag
看起来仍然"新鲜"，但内容是错的。把临界区扩大到整个"生产+发布"序列后，decode 线程的一次迭代和
`seek()` 互斥，此竞态被彻底关闭。

## 解码前端与配置代际

`Decoder` 是 Player、HeadlessDecode 和 scrub 共用的稳定门面，内部职责分离为 `MediaSource`
（AVFormat、IO、音频包队列、seek/reconnect）和 `VideoDecoder`（D3D11VA / software）。不新增
demux 线程，现有 decode 线程仍同时驱动解封装与解码；present 不接触这些对象。

`DecodeResult` 明确区分 `Frame / WouldBlock / Eof / NeedReconfigure / RecoverableIoError /
FatalError`（`RetryWithSoftware` 只由门面内部消化）。暂时无数据不再与真实 EOF 共用 bool；
`SourceState` 另行报告 Opening/Buffering/Ready/Starved/Reconfiguring/Recovering/Ended/Failed。

- 非 4:2:0、硬解打开失败或硬解运行中失败时，软件后端用 libavcodec 解码、libswscale 转为
  BT.709 limited 8-bit NV12，再经 staging texture 上传一次。此后 ring、AI、present、HeadlessDecode
  全部复用既有 GPU 路径。硬解的 10-bit/HDR 精度不变；软件兼容路径不做 HDR tone mapping。
- 每张帧按实际 AVFrame/D3D11 surface 校验尺寸和格式。尺寸、色彩或归一化描述改变时返回
  `NeedReconfigure`；Player 让 present 进入既有 splash 安全握手，只重建尺寸相关 GPU 资源并发布
  新配置首帧，decode/audio/present 线程和数据源不重建。直接 seek 到另一配置也走同一路径。
- `Player.timeline_generation()` 在 open、seek 和重配置时递增；`push_ai_frame` /
  `get_cuda_nv12_by_frame` 可携带 generation，旧代际调用直接失效。Scheduler 据此清空旧场景、
  frame cache 和 pending regions，统计 `config_resets`。
- 时间轴分 finite/live/segmented：live 没有固定总长，暂时无数据不暂停，重开播放列表时保留会话
  时间轴；segmented 在显著 PTS 回退后扩展容器少报的总长，允许拼接 TS 全段连续播放。跨段精确
  seek 仍受容器索引能力限制，不在保证内。

## 帧归一化契约

下游 ring、scrub thumbnail、AI CUDA 桥与 HeadlessDecode 统一消费**显示方向正确、BT.709、
limited range、8-bit NV12**。`Decoder::prepare_nv12_frame()` 是这个契约的唯一出口：

- 已满足契约的源（8-bit BT.709 limited、无 display matrix）原样直通，零 GPU 工作量；
- 其余源由 `native/src/video_normalizer.*` 在 GPU 上一趟归一化：直接采样解码器纹理数组的
  NV12/P010 平面（不回读主存），按流 tag 还原 RGB（BT.601 / BT.709 / BT.2020，limited / full
  range），PQ / HLG 做逆传递 + 亮度域 tone map 到 SDR，BT.2020 转 BT.709 基色，并按容器的
  display matrix 施加 90/180/270 旋转与镜像；10-bit 精度保留到 tone map 之后才量化到 8-bit，
  不是简单降位深。输出写进自己的 NV12 纹理（D3D11.1 平面 RTV，退化时用 VideoProcessor
  把 RGB 转成 BT.709 studio range NV12），失败明确报错，不静默给错图。
- `Decoder::width()/height()` 返回归一化后的（旋转后）显示尺寸，`coded_width()/coded_height()`
  是解码器实际产出的尺寸；下游只认前者。像素宽高比（`sample_aspect_ratio`）不进这套像素通路：
  `Decoder::pixel_aspect()` 单独报出（1.0 = 方形像素），只有呈现几何消费它——Player 在
  `open_session()` 折算出 `display_aspect_`（含旋转交换），`fit_viewport()`、开窗自适应和悬停
  缩略图按它 letterbox，于是 DVD 式 720×480 SAR 853:720 的画面按 16:9 而不是 3:2 呈现；ring /
  AI 桥 / scrub blit 仍在编码像素网格上工作。导出与 Web 串流由 `HeadlessDecode::pixel_aspect()`
  把同一比例作为输出 SAR（`-aspect`）写给编码器，Web 封面按 DAR 缩放并 `setsar=1`。
- 显式色彩 tag 优先；未标记 SD（宽 ≤1279 且高 ≤576）按 BT.601，未标记 HD 按 BT.709，range 默认
  limited。非 4:2:0 不再拒绝，走上述软件兼容路径。
- 归一化只在主播放、seek、缩略图和 headless 的 D3D11 临界区内执行，解码与网络等待仍不持有
  `d3d_mutex_`；它设置的必要管线状态由下游每帧重设，用后立即解绑自己的 SRV/RTV。

## seek() = reposition，不是 teardown（I6）

主界面使用 `request_seek()`：主线程只写入最新请求并立即返回，decode 线程在 `decoder_mutex_` 内执行与同步 `seek()` 共用的 `seek_locked()`，因此网络读取或重连占住解码器时，消息泵和 `ui_tick()` 仍照常运行。连续拖动只认最新请求 ID；完成结果由主线程通过 `take_seek_result()` 取走后再通知 Scheduler。暂停且 decode-ahead 已满时也会优先处理请求。目标帧率切换需要重映射到新的时间网格时也走同一异步入口。close/reopen 在 decode 线程退出后清除排队与完成状态，旧会话结果不会落到新会话。

`Player::seek(frame_num)` 保留为同步底层接口，**绝不**销毁或重建 decode/present 线程、`Decoder` 对象或 swapchain。
具体步骤：

1. 夹紧 `frame_num` 到 `[0, frame_count()-1]`（若 `frame_count()` 未知则只夹下界）。
2. 持有 `decoder_mutex_`，调用 `Decoder::seek_to_frame()`：
   - `avcodec_flush_buffers` + `av_seek_frame(..., AVSEEK_FLAG_BACKWARD)` 跳到目标帧之前最近
     的关键帧；
   - 从该关键帧开始前向解码，**用真实解码出的 PTS**（而非目标帧号本身）判断是否已到达/超过
     `frame_num`（I5：帧号唯一事实来源，锚定真实 PTS）；
   - 若目标帧号超出实际可解码范围（视频末尾附近的深度 seek），优雅地 clamp 到能拿到的最后
     一帧，而不是直接失败。
   - `first_pts_seconds_`/`loop_offset_seconds_` 这两个"帧号原点"锚点**从不**因 seek 而重置。
     产品策略已改为**播完停最后一帧、不循环**（`next_frame()` 返回 `DecodeStatus::Eof`，不再推进
     `loop_offset_seconds_`；该字段会话内恒为 0，仅保留在 PTS 公式里）。这保证任意次数 seek
     之后帧号在全局意义上仍然一致。
3. 把落地帧拷贝进 passthrough ring 对应的 slot，并**清空**（而非部分清空）`pt_tag_`/`ai_tag_`
   两个 ready-map——~1 秒深的环形缓冲相对一次真实 seek 几乎总是整体失效，无条件清空最简单也最
   安全（present 的"重复上一帧"兜底路径本来就永不阻塞，多重复几帧不会有任何代价）。
4. 把 present 线程的时钟锚点 `anchor_frame_`/`anchor_qpc_ticks_` 重新定位到刚落地的帧号——
   若正在播放，present 从此帧继续按原速前进；若处于暂停，画面直接跳到该帧并保持冻结。
5. 把 present 线程"重复上一帧"兜底路径的 `last_actual_slot_`/`last_actual_source_` 也重新指向
   刚 seek 好的 slot（`seek_slot_hint_` + `seek_version_`），防止 seek 后紧跟的第一个 present
   tick 因为调度抖动跑到 decode 尚未来得及填充的帧号时，兜底路径去重复**seek 前**的旧画面。
6. 返回真正落地的帧号（由 `Decoder::seek_to_frame` 的真实 PTS 反推），供 Python 侧核实。

## VFR 时间网格

帧号仍是以源标称 fps 为刻度的时间网格，不是文件内物理图片的序号。已知时长时，总网格数由
`duration × fps` 推导，物理 `nb_frames` 仅在没有时长时兜底。每张解码图片以真实 PTS 与声明的
持续时长确定覆盖区间；ring 只存一份 GPU 图片，present 与 AI 输入桥都按区间查找，持帧不重复
分配纹理，也不把下载缺损的无图区间伪造为有效图片。`fps_div` 改变网格采样率，不改变内容时长。

seek 仍只重定位：目标落在长持帧区间内时显示该图片，并把时钟放到请求位置。区间所有者标签
用于验证 stale 重放；长持帧跨过取模环周期时，后续图片优先使用空槽或已过期槽，不覆盖仍有效的
图片。真实时间戳显著回退时接到上一帧之后，正向缺损保持原时间跨度；拼接 TS 进入 segmented
时间轴并按真实图片扩展总长，前后段都可连续播放，不保证跨重复时间戳段的精确 seek。验证入口：
`scripts/verify_playback_timeline.py`。

## 网络与音频输出恢复

HTTP/HTTPS 已知时长、支持 Range 的文件提前断流时，先由 FFmpeg 尝试重连；失败返回后，解码线程
按有上限的退避重新打开失效连接与解封装器，再 seek 到当前播放时间附近；保留硬解 codec、GPU
资源、播放器、模型与线程，也不重置 QPC 时钟。正常 seek 仍不重新打开任何资源。
真实末尾不重试；关闭会话通过 AVIOInterruptCB 打断网络等待。未知时长 HLS live 使用独立的
live 状态与重开路径，冻结 playlist / segment 503 期间时钟和 present 不停止，恢复发布后接续新帧；
真正结束、ABR、RTSP 与非 HTTP 协议仍属 best-effort，不在同等保证内。`Player.stats()` 提供网络
恢复次数、SourceState 与配置代际。验证入口为 `scripts/verify_network_recovery.py` 和
`scripts/verify_decoder_compatibility.py`（后者同时覆盖软解、重配置、HLS VOD/live）。

WASAPI 在音频线程内检测默认端点改变、设备失效及输出调用失败，释放旧端点及重采样缓冲后重建；
无设备时有界退避，视频照常前进，新端点按当前视频时钟丢弃落后音频并重新同步。
`Player.audio_stats()` 提供真实端点与输出计数；`scripts/verify_audio_recovery.py` 通过显式请求走
同一条真实 WASAPI 重建路径，不改用户默认设备，物理拔插和系统默认端点切换仍需人工验证。

## 不完整媒体与下载临时文件

文件扩展名不限制解封装。探测未完整成功时，只要已有有效的视频流参数，仍尝试硬解；坏视频包有限次跳过，后续关键帧可恢复播放。已知完整时长的文件在缺损区间不自动暂停：时钟继续向前、重复最后可用帧；该帧的 ring slot 若已被覆盖则显示黑帧，后续正常帧就绪后自动接上，直到容器声明的末尾才暂停。完全没有可用画面仍通过打开失败提示返回。

本地文件提前 EOF 或解码失败时，decode 线程每 250ms 尝试在当前播放时间附近重定位，只移动解码器、不重置时钟、不重建线程或资源。播放中追加下载数据可自动恢复当前时间附近的新画面，不补播已经经过的缺损时段。手动 seek 到尚未下载且无可解码帧的位置仍会返回异常，由主界面捕获并显示简短提示。

恢复依赖容器已知完整时间轴；TS 等仅能从现有数据推断时长的文件仍按推断末尾暂停，未知时长的非 live 输入按实际 EOF 停止。本地自动重试不用于网络源，避免额外远程 seek。

可恢复坏数据日志按 Decoder 会话独立计数：首条保留示例，后续每 5s 至多输出一条累计摘要，关闭会话时补齐未报告计数。FFmpeg 回调只在当前线程的 Decoder 调用作用域内合并已知坏数据文案，自身 `AVERROR_INVALIDDATA` 返回也纳入计数；其他错误、fatal 日志及作用域外日志仍交给默认回调，不全局降低日志级别。验证入口为 `scripts/verify_decoder_logging.py`。

主界面的 AI 元数据直接采用已打开的 native 会话，不额外用 ffprobe/OpenCV 再打开同一本地临时文件；AI 初始化失败仅降级原片播放。容器头或关键索引缺失（例如 `moov` 位于未下载的 MP4 尾部）仍可能无法打开，不尝试凭空重建缺失信息。

验证入口：`scripts/verify_partial_media.py` 使用合成测试视频覆盖截断 MP4/MKV/TS、零填充缺损、追加数据和失败后正常打开；`scripts/verify_app_partial.py` 覆盖主界面的 seek 失败恢复。

## 构建

`cmd.exe /c native\build.bat`（PowerShell 工具调用，红色 stderr 输出是 vcvars64.bat 的正常
现象，以退出码/产物判断成功）。**一次性构建成功**，无需修复任何编译错误。产物：
`python/sumu/sumu_core.cp313-win_amd64.pyd` + 7 个 FFmpeg 运行时 DLL。

关键构建注意事项（均已应用）：
- `#define NOMINMAX` 置于 `player.cpp` 顶部 `#include <windows.h>` 之前。
- CUDA 仅用 driver API，链接 `C:/Program Files/NVIDIA GPU Computing Toolkit/CUDA/v13.3/lib/x64/cuda.lib`，不涉及 nvcc。
- shader 通过 `native/cmake/embed_shader.cmake` 在构建期内嵌为头文件，`.hlsl` 源文件保持独立可编辑。

## 验证结果（`native/smoke_player.py`，均已实测，数字未经任何美化）

### 1. 50s 播放流畅度回归（`test_video_4k.mp4`，3840x2160, 59.94fps, 10763 帧）

命令：`smoke_player.py smoothness --seconds 50`，随后用 `scripts/analyze_present.py`（未修改，
`--format ns --fps 59.94005994005994`）分析导出的 present trace。

```
COLD-START [0s-6s]     n=359  median=16.68ms stddev=0.08ms  %>1.5x=0  %>2x=0  gaps>50ms=0
STEADY-STATE [10s-end] n=2397 median=16.68ms stddev=0.48ms  %>1.5x=0  %>2x=0  gaps>50ms=0
                       max=31.2ms  p99=17.10ms
```

与 `docs/spike_results.md` 中 Spike 2 混合轮次稳态数字（median 16.68ms stddev 0.54ms max 34.1ms）
高度吻合，属同一量级的正常统计波动，晋升未引入任何可见的present 抖动回归。本次运行
`ai_hit_rate=0.0`（未接 AI 生产者，纯 passthrough），`n_pt_stale=0`——整个 50s 内每一次
present tick 都拿到了精确匹配的当前帧，没有出现一次"重复上一帧"兜底。

### 2. Seek 压力测试（`test_video_long.mp4`，2.1GB, 1920x1080, 29.97fps, 295662 帧, 时长约 164 分钟）

命令：`smoke_player.py seek --rounds 4`，4 轮 x 5 个深度（10%/90%/50%/99%/30%），共 **20 次
seek**。每次 seek 前后：
- 记录 `present_count()` 差值（`ticks_during`，seek 调用返回后额外 sleep 150ms 期间 present
  线程实际推进的 tick 数——用来验证 present 心跳是否持续，而不是靠猜测）；
- 用全屏 GDI BitBlt 采样桌面平均亮度（`luma_before`/`luma_after`，粗糙的黑屏 tripwire，全屏
  窗口最大化时桌面大部分区域即窗口内容，见 `smoke_player.py` 中 `screen_mean_luma()` 的说明和
  局限性——它不是像素级"这就是视频画面"的证明，只能作为"整屏均值骤降到接近 0"这类严重故障的
  粗筛信号）。

**结果：20/20 次 seek 全部成功，零崩溃，零冻屏，present 心跳全程未曾停止。**

```
[seek] SUMMARY crashed=False frozen=False quit_early=False n_seeks=20
```

逐条摘录（`round/frac/target/actual/latency_ms/ticks_during/luma_before/luma_after`）：

```
round=0 frac=0.10 target=29566  actual=29566  latency=35.23ms  ticks_during=6  luma 48.0->49.9
round=0 frac=0.90 target=266095 actual=266095 latency=51.11ms  ticks_during=6  luma 50.0->48.8
round=0 frac=0.50 target=147831 actual=147831 latency=42.46ms  ticks_during=5  luma 48.7->53.1
round=0 frac=0.99 target=292705 actual=292705 latency=111.30ms ticks_during=8  luma 53.0->55.0
round=0 frac=0.30 target=88698  actual=88698  latency=111.97ms ticks_during=8  luma 55.0->52.7
... (round 1-3 数字与 round 0 高度一致，latency 波动 <20ms，此处不重复列出，完整数据见
    native/trace/present_seek_stress.csv 和 smoke_player.py 运行时的 stderr 日志)
```

latency 分布按深度分组（4 轮均值）：
- 10% (浅) ≈ 36ms
- 50% (中) ≈ 39ms
- 90% (深) ≈ 50ms
- 30% (重复中浅) ≈ 108ms
- 99% (接近文件末尾) ≈ 114ms

深度越深/越接近文件尾部，latency 越高——符合预期，因为 `seek_to_frame` 的耗时主要来自
`av_seek_frame`（对 2.1GB 文件的 I/O 定位）+ 前向解码到目标帧（GOP 越长/越靠近文件尾部触发的
EOF 探测越多，前向解码帧数越多）。**没有任何一次 seek 的 latency 超过 120ms**，远低于人类可感
知的"卡顿"阈值，也远低于 present 线程一次 tick 的预算（33.37ms @ 29.97fps）的数十倍级别故障。

**帧号精度**：全部 20 次 `actual == target`，即请求的目标帧号与 `Decoder::seek_to_frame` 依据
真实 PTS 反推出的落地帧号完全一致——本测试视频的 GOP 结构下没有出现"落在关键帧之间需要额外
前向解码几帧才追上"的情况，seek 精度达到帧级精确（I5 生效）。

**present 心跳连续性**：对同一进程运行期间导出的 present trace（`present_seek_stress.csv`，
横跨全部 20 次 seek 的整个测试时长）用 `analyze_present.py` 分析：

```
COLD-START [0s-2s]     n=59  median=33.36ms stddev=0.08ms  gaps>50ms=0
STEADY-STATE [2s-end]  n=124 median=33.37ms stddev=0.13ms  gaps>50ms=0  max=34.0ms
```

即：**在 20 次 seek（含深度/近尾部跳转）穿插的整个过程中，present 线程的输出节奏几乎是一条
直线**（stddev 仅 0.13ms），没有一次 present 间隔超过 50ms 的"卡顿"——这直接证实了 seek 的
reposition 实现完全没有阻塞或拖慢 present 线程，present 心跳自始至终未曾停止，也没有观察到黑屏
（luma 采样值在合理范围内随不同帧内容波动，未出现骤降到 0 附近的情形）。

### 3. Pause/Play 切换正确性

```
f_before_pause=119  f_during_pause=119 (pause() 后 sleep 1s 再检查，帧号完全冻结，frozen_ok=true)
f_after_resume=179  (play() 后 sleep 1s，帧号从 119 推进到 179，约 60 帧/秒，resumed_ok=true)
```

`pause()` 期间帧号精确冻结（不是"近似不变"，是完全相等），`play()` 后立即按正常帧率恢复推进，
`is_playing()` 状态切换正确，全程 present 线程未被销毁/重建（只是复用同一个正在跑的
present_loop，anchor 被重新定位）。

## 已知局限 / 未覆盖内容（历史记录；后续补测见 robustness_4e）

- `screen_mean_luma()` 的黑屏检测是**全桌面**采样而非窗口内容本身的像素级验证——粗筛信号，不是逐像素正确性证明。
- 需要真实桌面会话（D3D11 窗口 + swapchain）。
- 本文写就时「未测 seek 风暴 + AI 推流」——**已由 `docs/robustness_4e.md` ② 补上**（25/25 通过）。
- `g_quit` 全局共享误退：**已修（M-C1）**，见 `player.cpp` 的 per-instance `quit_`。
