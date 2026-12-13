"""TUI 屏幕：按家族分文件，家族内的共享骨架同目录。

本地列表家族（数据全在内存的跨源条目列表）
  local_list.py       LocalListScreen：分页挂载 / 改宽重排 / 已读同步 / 换篇的骨架
  favorites.py        收藏屏（F3）
  search.py           本地搜索屏（F6）
主屏家族（四层继承链 Setup → Nav → Read → Main + 两个协作者，各层一职）
  main_setup.py       MainSetupScreen：启用集与当前位置、首启 / F2 的生效流程
  main_nav.py         MainNavScreen：三面板方向键导航与切站切流
  main_read.py        MainReadScreen：行集、过滤与已读同步
  main.py             MainScreen：compose 与样式、两侧导航的渲染、键位接线
  main_feed.py        FeedFlow：取数上屏协作者（刷新 / 加载更多 / 整批上屏 / 重排）；
                       滚动补货只当宿主，引擎是 ui/scroll_load.ScrollLoad（self.fill）；
                       首屏先攒够一屏再一次上屏（_first_screen）
  main_resume.py      ResumeTracker：续读位置协作者（回到上次的位置、定稿时用掉）
阅读家族（列表 -> 详情 -> 回答，层层递进）
  reading.py          ReadingScreen / PagedReadingScreen：重排、滚动加载（同一台引擎的
                       宿主）、换目标的骨架
  detail.py           详情屏（问题 / 帖子 / 推文）
  answer.py           回答屏（回答全文 + 评论区）
弹层
  dialogs.py（上一级）、help.py、language.py、links.py、source_setup.py、
  subscriptions.py、theme.py

主屏家族的状态归属（谁声明、谁初始化、谁改）：

  状态                        归属               谁改
  --------------------------  -----------------  ----------------------------------------
  sources / source_idx /      MainSetupScreen    F2 生效流程、导航层挪位置、
  feed_idx / _feed_memory                        ResumeTracker.restore
  _subs_dirty                 MainSetupScreen    源管理屏的回调
  _pane                       MainNavScreen      方向键导航
  items / _unread_only /      MainReadScreen     FeedFlow 置 items；F4 与 / 切开关
  _title_filter
  loader / new_count /        FeedFlow           只有 FeedFlow（MainReadScreen 在
  三列宽度 / 状态行文本 /                          F4 / 过滤词变化时调 fill.resume）
  补货的在途、停手与限流冷却 / 首屏攒批
  resume.target / cursor_id   ResumeTracker      restore / index_in / drop / 主屏的
                                                 VirtualList.Highlighted 处理器（经 mirror 记
                                                 cursor_id 与它所在的流）

阅读家族的状态归属（PagedReadingScreen 一层声明）：loader / _exhausted / _settled
（正文是否定稿：首批、上一批、重排都已收尾）归屏，只有定稿态才量几何取下一批；
补货的在途、停手与限流冷却归它名下的 ScrollLoad（self.fill），重排前先等它空闲。

滚动补货的引擎只有 ui/scroll_load.ScrollLoad 一台：主列表（FeedFlow.fill）、详情屏
楼层与回答屏评论（PagedReadingScreen.fill）各是一个宿主；滚动容器（FeedListView /
ReadingBody）发同一对消息 ViewScrolled / ViewResized，两边的屏用同名处理器接。

依赖方向：上层只经「根层声明的协作者（self.flow / self.resume）+ 自己的状态」
做事；仍需叶子实现的只有两个刷新钩子（_refresh_tabs / _refresh_sidebar——控件是
叶子 compose 的；重建本体只经合并式调度排程，两条导航都不会交错挂载）。
"""
