# Jinja2 `import` / `include` 上下文生命周期、模块复用边界与宏参数作用域分析

> 分析命题：**模板模块导入与 include 在连续渲染中，对上下文、模块复用和顶层副作用的处理不同；传入值不能悄悄污染下一次请求。**
>
> - 分析对象：本工作区 Jinja2 源码（`pyproject.toml:3` 标注 `version = "3.2.0.dev"`，`CHANGES.rst:7` 为 `Version 3.2.0 — Unreleased`；Git HEAD `5ef7011 Merge branch 'stable'`）
> - 运行环境：仓库自带 `.venv`（Python 3.12.3），`jinja2.pth` 以可编辑方式指向 `src/`，即所有结论均针对**当前工作区实际源码**，而非 site-packages 中的其他版本
> - 方法：① 通读解析器 / 编译器 / 运行时 / 环境四层实现；② 用 `Environment.compile(..., raw=True)` 导出六种指令的真实生成代码；③ 编写 18 组行为探针（E1–E18）动态验证；④ 运行仓库测试建立基线（`tests/` 除 `test_async.py` 外 **835 passed**，`tests/test_async.py` **76 passed**，合计 911 全绿）
> - 报告日期：2026-12-04
> - 复现实验编号 E1–E18 的关键输出见 §4 与 §8；可直接运行的断言脚本见 **附录 A**（已在本环境执行通过）

---

## 0. 结论速览（直接回答命题）

1. **通过 `Template.render(**kwargs)` 传入的请求级值，每次渲染都落在全新的 `Context` 和全新的父字典中，不会进入任何被缓存的导入模块。** 同一 `Template` 对象连续渲染不同请求时，默认 `{% import %}` 复用的模块顶层只执行一次，且其上下文快照里根本没有 render 变量（E1、E13、E0 集成实验）。因此**标准用法（请求数据走 `render()`）下不存在"传入值悄悄污染下一次请求"的通道**。

2. **指令层存在四条生命周期不同的执行路径**，"import 都缓存、include 都带上下文"这种直觉只在默认参数下近似成立，显式 `with/without context` 会改变路径：

   | 指令形式 | 生成代码的关键调用 | 上下文来源 | 模块对象 | 顶层代码执行次数 |
   |---|---|---|---|---|
   | `{% import 'x' as m %}`（默认） | `get_template(...)._get_default_module(context)` | 被导入模板自己的 globals + 导入方 globals 的**名称差**旁路 | 通常是 `Template._module` 单例 | 每个 `Template` 对象**一生一次**（旁路模块除外） |
   | `{% import 'x' as m without context %}` | 与默认**完全相同**（解析后 `with_context=False`） | 同上 | 同上 | 同上 |
   | `{% import 'x' as m with context %}` | `get_template(...).make_module(context.get_all(), True, <frame locals>)` | 当前渲染上下文的**快照** + 当前帧局部变量 | **每次语句执行新建** `TemplateModule`，不写 `_module` | 每次到达该语句都执行（循环中 N 次） |
   | `{% from 'x' import a %}` / `with context` | 上述两种模块路径 + `getattr(module, name, missing)` | 同上对应路径 | 同上 | 同上 |
   | `{% include 'x' %}`（默认 = `with context`） | `template.root_render_func(template.new_context(context.get_all(), True, {}))` | 当前上下文快照 + 帧局部 | **不产生 TemplateModule**，直接流式执行根函数 | 每次 include 执行一次 |
   | `{% include 'x' without context %}` | `yield from template._get_default_module()._body_stream`（同步） | 缓存模块构建时的空上下文 | 复用 `_module` 的**预渲染事件列表** | 顶层只执行一次，之后重放事件 |

3. **唯一跨请求长期存活的状态是 `Template._module` 单例**（`environment.py:1419-1444`、`environment.py:1511-1548`）。它在首次默认导入时懒构建，顶层模板体执行一次，导出的宏与顶层 `{% set %}` 变量被复制为 `TemplateModule` 属性；宏是闭包，永久持有该模块自己的 `Context`。这与 Python 模块语义一致，也是文档所说"imports are cached"（`docs/templates.rst:1190`）的落地方式。

4. **需要警惕的真实粘滞/污染边界有四个**（均有实验证据，见 §4）：
   - **B1（最贴近命题）**：若把请求级数据通过 `Environment.get_template(name, globals={...})` / `from_string(..., globals={...})` 传给**被导入模板本身**，并使其 `_module` 得以构建，则**第一个请求的值被固化进缓存模块**；后续 `globals=` 更新只改 `ChainMap` 第一层，不会刷新已构建的 `_module`（E3、E15B、E15C）。父模板自己的 `globals=` 则有名称差旁路保护（E15A）。
   - **B2**：Jinja 隔离的是**名字绑定**（`{% set %}` 重绑只写新 Context 的 `vars`），不隔离对**共享可变对象**的原地修改（全局 list/dict/Namespace、缓存模块的 `{% set %}` 容器）（E10、E11）。
   - **B3**：`Template._module` 的 check-then-set **没有锁**；冷启动并发首访（多线程或 asyncio.gather）会让顶层副作用执行 N 次、调用方拿到 N 个不同模块（E14、E16）。`LRUCache` 自身有锁（`utils.py:450`），但保护不到 `_module` 发布。
   - **B4**：`with context` 的 import/include 每次执行都重建上下文与模块、重跑顶层；若顶层有写共享外部状态的副作用，其发生频率等于语句到达次数（E4、E12），这不是泄漏但容易被误认为"缓存失效"。

5. **宏参数作用域是纯 Python 函数局部作用域**：宏被编译成定义所在 `root(context)`（或外层宏）内的嵌套函数，参数经 `Macro.__call__` 按位置/关键字装配，缺失参数填 `missing` 哨兵后由生成代码替换为 `Undefined`；参数从不写入 `Context`，不跨调用共享（E9）。宏体内的自由变量解析到**宏定义所属模块的 Context 闭包**，而不是调用点上下文（E7）；唯独 `{% call %}` 传入的 `caller` 块是在**调用方帧**中编译的闭包，反向持有调用方作用域（E8）。

---

## 1. 分析方法与证据坐标

### 1.1 四层实现与关键坐标

| 层 | 文件 | 职责 |
|---|---|---|
| 语法解析 | `src/jinja2/parser.py:329-400` | 解析 `with/without context` 标志；设定各指令默认值 |
| 代码生成 | `src/jinja2/compiler.py` | 把指令翻译成对 `environment` / `context` / 运行时类的调用 |
| 运行时 | `src/jinja2/runtime.py` | `Context`（`:145`）、`new_context`（`:93`）、`Macro`（`:662`）、`Context.call`（`:262`） |
| 环境/模板 | `src/jinja2/environment.py` | `Environment` 模板缓存（`:956`）、`Template.render`（`:1272`）、`make_module`（`:1386`）、`_get_default_module`（`:1419`）、`TemplateModule`（`:1511`） |
| 缓存/加载 | `src/jinja2/utils.py:432`（`LRUCache`）、`src/jinja2/loaders.py:612`（`ModuleLoader`） |

### 1.2 探针实验索引

所有探针均使用 `DictLoader` + 仓库 `.venv` 解释器，以 heredoc 直接执行（不在工作区留下脚本文件）。下文以 **E#** 引用。

| 编号 | 验证内容 | 关键结果 |
|---|---|---|
| E1 | 同一父模板连续 2 次 `render(req=...)`，默认 import | 模块顶层执行 **1 次**；宏显式参数随请求为 A/B；render 变量 `req` 在宏内为 `NONE` |
| E2 | 父模板 `from_string(..., globals={"req":...})` 触发名称差旁路 | 旁路模块可见 `GLOBAL_REQ`，`mod._module is None`；随后普通父模板才构建缓存模块（顶层第 2 次），且看不到 `req` |
| E3 | 对已缓存的被导入模板反复 `get_template(globals=...)` | ChainMap 第一层 `G1→G2` 更新；已建 `_module` 宏仍返回 `G1`；同名 globals 的父模板也拿到 `G1`（名称差为空） |
| E4 | `import ... with context` 连续 2 次渲染 | 顶层执行 1→2 次；两次分别看到 `req=A/B`；`_module` 始终 `None` |
| E5 | `include`（默认 with context）内 `{% set outer=... %}` | 包含前后父模板的 `outer` 均为 `OUTER`，包含内为 `INNER`，绑定不回漏 |
| E6 | `include ... without context`，一次渲染内两次 + 第二次渲染 | 顶层副作用总计 **1 次**；两处输出均重放 `[NONE]`，第二次渲染同样 |
| E7 | 被导入宏内部 `{% include %}` 引用调用方变量 | 默认 import → `x=NONE`；`with context` import → `x=CALLER_X` |
| E8 | `{% call %}` 的 caller 块访问调用方变量 | caller 内可见 `secret=S`、`req=R`（反向闭包） |
| E9 | 宏默认参数 / 隐式 `varargs` / `kwargs` / 缺失必填参数 | 参数装配正确；`f()` 缺参不抛错，形参为 `Undefined`，输出为空 |
| E10 | 经 env globals 传入共享 list，缓存模块宏原地 append | 两次渲染后共享 list 累积 `['a','b','a','b']`（对象突变跨请求） |
| E11 | 缓存模块顶层 `{% set bag=[] %}` + 宏 append | `t.module.bag` 在两次渲染间累积，状态固化于 `_module` |
| E12 | import 语句位于 `for` 循环内 | 默认 import：3 次迭代 × 2 次渲染顶层仍 **1 次**；with-context：每渲染 3 次、两渲染共 **6 次** |
| E13 | render 关键字与模块内变量同名 `u` | 两次渲染宏内均 `u=NONE`，render 值无法进入缓存模块 |
| E14 | 8 线程屏障并发首次访问 `t.module` | 顶层执行 **8 次**，返回 **8 个不同 `TemplateModule`**，最终 `_module` 只是其中之一 |
| E15A | 每请求对**父模板** `get_template(page, globals={"request":req})` | 两次请求导入的 widget 分别看到 R1/R2；`widgets._module is None`（名称差旁路生效） |
| E15B | 每请求对**被导入模板自身** `get_template(w, globals={"request":req})` + `.module` | R1 固化；R2/R3 时 ChainMap 覆盖层已是 R3，模块输出仍 `WIDGET request=R1` |
| E15C | 被导入模板顶层 `{% set label = request %}` | `m.label` 首次为 `R1`，后续 globals 改 R2 后仍为 `R1` |
| E16 | async env 下 `asyncio.gather` 8 个 `_get_default_module_async()` | 顶层执行 **8 次**、8 个不同模块（竞态同构） |
| E17 | `SandboxedEnvironment` 重复同样矩阵 | 生命周期与普通环境一致：默认 import 顶层 1 次，render 变量不可见，显式参数正常 |
| E18 | `cache_size=0` / `cache_size=1` / `cache.clear()` | `cache_size=0` 时 `env.cache is None`，两次渲染模块顶层执行 2 次；LRU 容量 1 时旧模板被驱逐；`clear()` 后长度 0 |
| E0 | 三请求集成模拟（默认 import + with-context import + 上下文 include + 无上下文 include） | 输出逐请求正确隔离；默认模块与无上下文 include 顶层副作用各 1 次；with-context 模块 `_module=None`（输出见 §4.8） |

---

## 2. 三层缓存/生命周期模型

理解全部差异的关键是区分三个不同的"复用单元"。它们各自有独立的生命周期：

```
┌──────────────────────────────────────────────────────────────────────┐
│ L0  Environment.cache  (LRUCache, 默认 capacity=400)                   │
│   key = (weakref.ref(loader), template_name)   environment.py:961     │
│   value = Template（编译产物 + root_render_func + blocks + globals）   │
│   注意：globals= 不参与 key；cache_size=0 → cache=None；<0 → 无界 dict │
└──────────────────────────────┬───────────────────────────────────────┘
                               │ 同一个 Template 对象被多次 render / import
┌──────────────────────────────▼───────────────────────────────────────┐
│ L1  Template._module : TemplateModule | None   （每个 Template 至多一个）│
│   懒构建：_get_default_module()  environment.py:1441-1442             │
│   构建时执行一次 root_render_func(ctx)，事件存入 _body_stream           │
│   context.get_exported() 复制到模块 __dict__（宏、公开 set 变量）      │
│   宏闭包持有构建时的 Context；之后跨 render / 跨请求复用               │
└──────────────────────────────┬───────────────────────────────────────┘
                               │ 每次 render / 每条 with-context 语句
┌──────────────────────────────▼───────────────────────────────────────┐
│ L2  Context（每次 Template.render 新建；with-context import/include    │
│     再新建派生 Context / Module）                                      │
│   parent: 名字解析的底层映射（render 时 = dict(template.globals,      │
│            **render_vars) 的全新 dict；with-context 时 = get_all 快照）│
│   vars:   本模板顶层/帧内 set 的绑定（Context.__init__ runtime.py:174）│
│   exported_vars: 哪些 vars 名字进入 TemplateModule 导出               │
│   globals_keys: 构建 Context 时 globals ChainMap 的键集合             │
│   blocks: {name: [block_func, ...]} 的每上下文副本                    │
└──────────────────────────────────────────────────────────────────────┘
```

### 2.1 L0：`Environment` 的模板缓存只缓存编译产物，不缓存渲染状态

`Environment._load_template`（`src/jinja2/environment.py:956-978`）：

```python
cache_key = (weakref.ref(self.loader), name)
if self.cache is not None:
    template = self.cache.get(cache_key)
    if template is not None and (
        not self.auto_reload or template.is_up_to_date
    ):
        # template.globals is a ChainMap, modifying it will only
        # affect the template, not the environment globals.
        if globals:
            template.globals.update(globals)
        return template
template = self.loader.load(self, name, self.make_globals(globals))
if self.cache is not None:
    self.cache[cache_key] = template
return template
```

要点：

- 缓存键**只有 loader 弱引用和模板名**，与调用方传入的 `globals`、与 `render()` 参数都无关。同名模板在整个环境生命周期内（LRU 未驱逐前）是**同一个 `Template` 对象**。
- 缓存命中且 `globals` 非空时，执行 `template.globals.update(globals)`。`Template.globals` 是 `make_globals` 返回的 `ChainMap(per_template_overlay, environment.globals)`（`environment.py:1110-1130`），`ChainMap.update` 写入**第一个映射**（模板级覆盖层），所以不会污染 `environment.globals`，但会**改变这个共享 Template 后续可见的模板级 globals**（E3/E15B 据此成立）。
- 缓存容量语义（`environment.py:83-94` `create_cache`）：`cache_size=400` 默认 LRU；`0` → `None`（完全不缓存 Template，每次重新加载/编译，E18 中两次渲染产生两次模块顶层执行）；负数 → 普通 `dict`（无驱逐）。`LRUCache` 的 `__getitem__/__setitem__/clear` 均持 `self._wlock`（`utils.py:450,497-530`）。
- `jinja2.clear_caches()`（`utils.py:127-137`）只清 `get_spontaneous_environment` 的 `lru_cache` 和 lexer 缓存，**不清 `Environment.cache`**；要清模板缓存需显式 `env.cache.clear()`（E18 验证长度归 0）。
- `Environment.overlay()`（`environment.py:387-456`）通过 `copy_cache` 复制一个**新的空 LRU 容器**并浅拷贝其中的 Template 引用——overlay 与原环境共享同一批 `Template` 对象，因此也共享各自的 `_module`。

### 2.2 L1：`Template._module` 是"导入模块"的真正复用单元

`TemplateModule` 构造（`environment.py:1511-1535`）：

```python
def __init__(self, template, context, body_stream=None):
    if body_stream is None:
        ...
        body_stream = list(template.root_render_func(context))   # 顶层体执行一次
    self._body_stream = body_stream
    self.__dict__.update(context.get_exported())                 # 导出宏/变量挂为属性
    self.__name__ = template.name
```

`Context.get_exported()`（`runtime.py:247-249`）只取 `context.exported_vars` 中登记的名字：顶层宏定义由 `visit_Macro` 生成 `context.exported_vars.add(name)`（`compiler.py:1338-1340`）；顶层公开 `{% set %}` 由 `pop_assign_tracking` 登记（`compiler.py:816-821`）；下划线开头的名字不登记（宏解析期直接报错，`parser.py:383-388`）。

`Template._get_default_module`（`environment.py:1419-1444`）是默认导入路径的核心，值得逐行理解：

```python
def _get_default_module(self, ctx: Context | None = None) -> "TemplateModule":
    ...
    if ctx is not None:
        keys = ctx.globals_keys - self.globals.keys()
        if keys:
            return self.make_module({k: ctx.parent[k] for k in keys})
    if self._module is None:
        self._module = self.make_module()
    return self._module
```

- `ctx` 是**导入方模板当前渲染 Context**（生成代码传入，见 §3.1）。`ctx.globals_keys` 是导入方 `Template.globals` 这个 ChainMap 的全部键（在 `Context.__init__` 中 `set(globals)`，`runtime.py:179`）。
- `self.globals` 是**被导入模板**自己的 ChainMap。两者末尾都链着同一个 `environment.globals`，所以差集通常只是"导入方通过 `get_template/from_string(globals=...)` 携带的模板级覆盖键"。
- 若存在差集键 `keys`：用 `ctx.parent[k]` 的当前值构造一个**全新的、不缓存的**模块（`make_module(vars)` → `new_context(vars, shared=False)`，`runtime.py:103-119` 会 `dict(importee.globals, **vars)` 生成独立父字典）。注释明确说明这是为了让"被导入模板能访问当前模板的 globals"，且该模块不应缓存（`environment.py:1426-1430`）。E2、E15A 验证此旁路按请求给出正确值且不触碰 `_module`。
- 若无差集：返回/创建 `self._module` 单例，其上下文是 `self.make_module()` → `new_context(None, ..., self.globals)`，父字典是 **`dict(self.globals)` 的一次性浅拷贝快照**（`runtime.py:108`）。此后即使 `self.globals` ChainMap 第一层被 `update` 改写，快照与已渲染的 `_body_stream` 都不会更新（E3、E15B、E15C）。
- 判定只看**键名集合差**，不看值。若同名键已存在于被导入模板的 ChainMap（例如该模板曾被 `get_template(name, globals={"request":...})` 加载/更新过），差集为空，直接走固化的 `_module`——这就是 B1 的机制根因。
- 异步变体 `_get_default_module_async`（`environment.py:1446-1458`）同构；异步模式下 `Template.module` 属性直接抛 `RuntimeError`（`environment.py:1432-1433, 1472`）。

### 2.3 L2：每次渲染的 `Context` 与 `render()` 的隔离

`Template.render`（`environment.py:1272-1292`）：

```python
ctx = self.new_context(dict(*args, **kwargs))
try:
    return self.environment.concat(self.root_render_func(ctx))
```

`Template.new_context`（`environment.py:1369-1384`）把 `self.globals` 作为 globals 传入 `new_context`（`runtime.py:93-119`）：

```python
if shared:
    parent = vars
else:
    parent = dict(globals or (), **vars)
```

即每次 render 的请求参数先经 `dict(*args, **kwargs)` 浅拷贝，再与模板 globals 合并进**又一个全新 dict** 作为 `Context.parent`。`Context` 自身的 `vars` 初始为空字典（`runtime.py:174`）。渲染结束后生成器被 `concat` 耗尽，Context 与根帧局部变量随调用栈释放（宏闭包除外——宏被模块持有时其闭包细胞保活，见 §6.3）。

`Context` 的查找顺序（`runtime.py:229-245`）是 `self.vars` → `self.parent` → `missing` 哨兵；`missing` 随后在模板表达式层被替换为 `environment.undefined`（生成代码 `(undefined(name=...) if l_x is missing else l_x)`）。

---

## 3. 六种指令形式的真实代码生成与生命周期

以下生成代码均由本工作区源码 `env.compile(src, name="main.html", raw=True)` 实际导出（缩进/行号有省略，标识符形如 `l_0_forms` 来自 `Symbols._define_ref`，`idtracking.py:53-58`）。

解析期默认值（`parser.py`）：

- `include`：`parse_include` 末尾 `parse_import_context(node, True)`（`parser.py:351`）→ **默认带上下文**；
- `import ... as`：`parse_import` 用 `parse_import_context(node, False)`（`parser.py:358`）→ **默认不带上下文**；
- `from ... import`：循环解析，未显式写则 `node.with_context = False`（`parser.py:398-399`）→ **默认不带上下文**；
- 显式 `with context` / `without context` 只把布尔标志置真/假（`parser.py:332-338, 366-374`）。

### 3.1 `{% import 'forms.html' as forms %}`（默认；`without context` 同码）

模板：`{% import "forms.html" as forms %}{{ forms.input("x") }}`

生成代码（`compiler.py:1109-1118` + `:1094-1107`）：

```python
l_0_forms = missing                      # 帧符号初始化（根 prologue）
...
l_0_forms = context.vars['forms'] = environment.get_template('forms.html', 'main.html')._get_default_module(context)
context.exported_vars.discard('forms')
...
yield str(context.call(environment.getattr(
    (undefined(name='forms') if l_0_forms is missing else l_0_forms), 'input'), 'x'))
```

生命周期：

1. `environment.get_template('forms.html', 'main.html')` 走 L0 缓存（`parent='main.html'` 会经 `join_path` 做相对名拼接，`environment.py:1012-1013`）；
2. `_get_default_module(context)` 按 §2.2 决定返回缓存单例或名称差旁路模块；
3. 链式赋值同时绑定 Python 局部 `l_0_forms` 与 `context.vars['forms']`；
4. `context.exported_vars.discard('forms')`（`compiler.py:1117-1118`）防止"导入进来的名字"被再次登记为本模板的导出——即**导入不产生再导出**（`from ... import` 同理，`compiler.py:1166-1173`）；
5. 后续 `forms.input(...)` 是对 `TemplateModule` 属性（`Macro` 实例）的调用，经 `context.call` 注入 EvalContext（§6.2）。

显式 `{% import ... without context %}` 解析出的 `with_context=False`，走同一 `else` 分支（`compiler.py:1106-1107`），**与裸 import 字节码等价**。文档把 `without context` 与 `with context` 并列为"会关闭缓存"的写法（`docs/templates.rst:1252-1254`），对 import 而言不准确（见 §9 缺口 G1）。

实验：E1 中两次渲染顶层副作用仅 1 次；E12 中该语句位于循环内、跨两次渲染共 6 次到达，顶层仍只 1 次。

### 3.2 `{% import 'forms.html' as forms with context %}`

生成代码（`compiler.py:1101-1105`）：

```python
l_0_forms = context.vars['forms'] = environment.get_template('forms.html', 'main.html').make_module(
    context.get_all(), True, {'forms': l_0_forms})
context.exported_vars.discard('forms')
```

对应 `Template.make_module(vars, shared=True, locals=...)`（`environment.py:1386-1399`）→ `new_context(..., vars, shared=True, self.globals, locals)`：

- `shared=True` 时 `parent = vars`，而 `vars = context.get_all()`。`Context.get_all()`（`runtime.py:251-260`）在 `context.vars` 非空时返回 `dict(self.parent, **self.vars)` **新字典**，否则直接返回 `self.parent`；
- 若 `locals` 非空，`new_context` 再 `parent = dict(parent)` 复制一次，并把 `locals` 中**值不是 `missing`** 的名字覆盖进去（`runtime.py:109-116`）；
- `dump_local_context(frame)`（`compiler.py:712-717` + `idtracking.py:145-156`）收集当前帧及符号父链上所有已存储名字到生成标识符的映射，即**编译期可知的活跃局部**（循环变量、`{% set %}`、外层宏参数等）在语句点的运行时值。

两个值得注意的细节（均由导出代码与探针确认）：

- 字典里包含自引用 `{'forms': l_0_forms}`，但该行 RHS 求值时 prologue 的 `l_0_forms = missing` 尚在，故传入的是 `missing`，被 `new_context` 的 `if value is not missing` 跳过——自引用实际无效，不会把模块自身塞进自己的上下文；
- 每次语句执行都调用 `make_module`，而 `make_module` **从不写 `template._module`**；`TemplateModule.__init__` 当场把被导入模板根函数完整执行一遍。因此 E4 中两次渲染顶层执行 2 次、`_module is None`；E12 循环 3 次迭代每次都重建（单渲染 3 次、两渲染 6 次）。

可见性：该模块的 Context 父链是导入方上下文在**语句执行那一刻**的快照 + 帧局部覆盖。它能看到 render 变量（E4 的 `req=A/B`）、循环变量（生成代码 `{'item': l_1_item}`）、宏内的参数与外层闭包变量（§6.3 的宏内 include 探针 E7）。但快照之后调用方再改的绑定不会回传到该模块。

### 3.3 `{% from 'forms.html' import input as f %}`（默认）

生成代码（`compiler.py:1120-1173`）：

```python
included_template = environment.get_template('forms.html', 'main.html')._get_default_module(context)
l_0_f = getattr(included_template, 'input', missing)
if l_0_f is missing:
    l_0_f = undefined(f"the template {included_template.__name__!r} (imported on line 1 in 'main.html') does not export the requested name 'input'", name='input')
context.vars['f'] = l_0_f
context.exported_vars.discard('f')
```

- 模块路径与 §3.1 完全相同（默认走 `_get_default_module(context)`）；
- 逐个名字 `getattr(module, name, missing)`；请求的名字不存在时生成带模板名/行号的 `Undefined`（懒报错，`tests/test_imports.py:95-99` 锁定 `UndefinedError` match "does not export the requested name"）；
- 别名绑定进当前 `context.vars` 与 Python 局部；导入名同样从 `exported_vars` 剔除。
- 因为拿到的是缓存模块上的同一个 `Macro` 对象，多次 `from import` / 多次渲染共享宏实例与它的闭包上下文。

### 3.4 `{% from 'x' import a with context %}`

模块构造换成 §3.2 的 `make_module(context.get_all(), True, dump_local_context(frame))`，其余 getattr/绑定逻辑相同。仓库测试 `test_import_from_with_context`（`tests/test_imports.py:198-205`）锁定了顶层 `{% set foobar = 42 %}` 后带上下文导入的宏能读到 42；导出代码显示 locals 为 `{'foobar': l_0_foobar, 'x': l_0_x}`（其中 `x` 是导入目标自身，求值时为 `missing` 被跳过）。

### 3.5 `{% include 'h.html' %}`（默认 = `with context`）

生成代码（`compiler.py:1068-1081`）：

```python
template = environment.get_template('h.html', 'main.html')
gen = template.root_render_func(
    template.new_context(context.get_all(), True, {})   # 顶层无其它帧存储时 locals 为 {}
)
try:
    for event in gen:
        yield event
finally:
    gen.close()
```

带循环/宏时 `{}` 会替换为 `dump_local_context(frame)`，例如 `{% for item in [1,2,3] %}{% include 'item_tpl' %}{% endfor %}` 导出：

```python
for l_1_item in [1, 2, 3]:
    _loop_vars = {}
    template = environment.get_template('item_tpl', 'main.html')
    gen = template.root_render_func(template.new_context(context.get_all(), True, {'item': l_1_item}))
    ...
```

与 import-with-context 的差别：

- include **不构造 `TemplateModule`**，直接用新 Context 驱动被包含模板的 `root_render_func` 生成器并把事件 yield 进当前输出；
- 新 Context 属于被包含模板（`template.new_context` 用的是**被包含模板**的 `self.blocks` 与 `self.globals`，`environment.py:1382-1384`），但父映射是调用方上下文快照；
- 被包含模板顶层的 `{% set %}` 写入它自己的 `context.vars`，不会写回调用方 Context（E5：`AFTER[OUTER]`）；
- 被包含模板里定义的宏只存在于那次根生成器的帧/闭包中，include 结束后不可被调用方取用——**要复用宏必须用 import**（文档 `docs/templates.rst:1143-1155` 对 include 的定位也是"渲染并输出"）；
- `finally: gen.close()` 保证生成器关闭（3.1.5 起对未关闭生成器的修复，见 `CHANGES.rst:34-38`）。

### 3.6 `{% include 'h.html' without context %}`

同步生成代码（`compiler.py:1088-1089`）：

```python
yield from template._get_default_module()._body_stream
```

异步分支（`compiler.py:1082-1087`）：

```python
for event in (await template._get_default_module_async())._body_stream:
    ...
```

这是最容易被误读的一条路径：

- 它调用 `_get_default_module()` 时**不传 ctx**，因此跳过 §2.2 的名称差旁路，直接拿/建 `Template._module` 单例；
- include 只消费模块的 `_body_stream`——即模块构建时 `list(root_render_func(ctx))` 得到的**预渲染字符串事件列表**（`environment.py:1531`）。之后每次 include（无论同一渲染内两次还是后续请求）都是 `yield from` 同一个列表；
- 因此被包含模板的顶层体**一生只执行一次**，顶层副作用只发生一次（E6：一次渲染内 include 两次 + 第二次渲染，`bump` 计数 1）；输出中依赖请求变量的部分在首次构建时就已固定为 `HIDDEN`（E6/E0）；
- 字符串事件不可变，重放同一批事件在输出层面安全；但顶层 `{% set %}` 产生的可变对象、顶层调用的副作用只在首次发生（与 L1 模块语义一致）。

### 3.7 Python API 与其他加载形式

- `Template.module` 属性（`environment.py:1460-1474`）= `_get_default_module()`（无 ctx），可在 Python 层直接访问导出（文档示例 `t.module.foo()`，`environment.py:1466-1470`；`docs/api.rst:178-179`  autoclass 成员 `module, make_module`）。探针 E15B/C 通过它观察到快照固化。
- `Template.make_module(vars, shared, locals)`（`environment.py:1386-1399`）**每次都新建模块**，可显式传入上下文；`make_module_async` 需配合 async 环境（`environment.py:1401-1417`）。
- `Environment.from_string(source, globals=...)`（`environment.py:1089-1108`）不走 loader 缓存，每次返回新 `Template`；但它的 `globals` 同样是 ChainMap 覆盖层，其中的键会作为"导入方 globals"参与默认 import 的名称差计算（E2）。
- `ModuleLoader`（`loaders.py:612-690`）加载预编译 `.py` 模板模块，经 `Template.from_module_dict` → `_from_namespace`（`environment.py:1230-1270`）装配出同样的 `Template`（`root`、`blocks`、`debug_info` 来自编译模块字典），因此 §2–§6 的复用与作用域规则完全适用；仓库 `tests/test_loader.py:201` `TestModuleLoader` 有专门覆盖（本次全套测试通过）。
- `Template` 直接构造（`Template(source, ...)`）走 `get_spontaneous_environment` 的 `@lru_cache(maxsize=10)`（`environment.py:69-72, 1186-1211`），相同配置共享一个临时 Environment；这是 Python 层便捷 API 的缓存，与请求级隔离分析无直接关系。

---

## 4. 连续渲染中的污染分析（命题核心）

### 4.1 安全基线：render 变量的完整隔离链路

一次 `page.render(req="u1")` 的数据流：

1. `render` 内 `dict(*args, **kwargs)` 生成入参浅拷贝（`environment.py:1287`）；
2. `Template.new_context` → `new_context(..., shared=False)` → `parent = dict(self.globals, **vars)` 再生成一个合并字典（`runtime.py:108`）；
3. `Context.globals_keys` 只记录 **`self.globals` ChainMap 的键**（模板级 globals + 环境 globals），**不含 render 关键字**（`runtime.py:179`）；
4. 默认 import 时 `_get_default_module(ctx)` 的差集 `ctx.globals_keys - self.globals.keys()` 因此**不可能包含纯 render 变量名**；缓存模块以空 vars 构建，其 Context 父字典是 `dict(importee.globals)`，也拿不到 render 值；
5. with-context import/include 虽然通过 `context.get_all()` 快照能读到 render 值，但拿到的是**当次渲染专用的新 Context/新 Module**，不挂在任何 `Template._module` 上，渲染结束即不可达（除非用户把宏/模块引用主动逃逸保存，见 §4.4）。

E1 与 E13 从两个角度验证：同一父模板连续渲染 `req=A/B`（E1）、以及故意让 render 关键字与模块内变量同名 `u`（E13），默认导入宏内始终解析为 `Undefined`→`NONE`，而显式传入宏的参数 `label` 随请求正确变化。

### 4.2 名称差旁路：模板级 globals 的"按名桥接"及其保护范围

E2 的序列最能说明该机制的设计意图（对应仓库已有测试 `test_import_with_globals`，`tests/test_imports.py:101-108`，但该测试用两个不同的 `from_string` 父模板、且顺序固定）：

- 父模板 P1 以 `globals={"foo": 42}` 创建并渲染 → 其 Context 的 `globals_keys` 含 `foo`，被导入 `module` 的 ChainMap 不含 → 差集 `{foo}` → `make_module({"foo": ctx.parent["foo"]})` 生成**一次性旁路模块**，宏输出 `[42|23]`，`module._module` 仍为 `None`，顶层执行计数 1；
- 随后普通父模板 P2（无 globals）渲染 → 差集为空 → 构建并缓存 `module._module`（顶层第 2 次执行），其中无 `foo` → 输出 `[|23]`；P2 第二次渲染不再执行顶层。

E15A 把同一机制放到"缓存父模板 + 每请求 `get_template(page, globals={"request":req})`"的真实形态下：父 Template 被 L0 缓存、其 ChainMap 第一层每次 `update` 为当前请求值；导入的 widget 因自身 globals 不含 `request` 而每次走名称差旁路，R1/R2 各自正确，`widgets._module is None`。**这说明即使应用采用"每请求给父模板传 globals"的非典型写法，只要请求数据放在父模板一侧、被导入模板自身不携带同名 globals，默认 import 也不会跨请求粘值。**

但注意桥接取的是 `ctx.parent[k]`（`environment.py:1439`），而 `ctx.parent` 是 `dict(template.globals, **render_vars)`——若某键同时由 render 提供，取到的是 render 覆盖后的值；然而进入 `keys` 的前提是该键在 `globals_keys` 中（即模板 globals 里存在同名键）。纯 render 新增键不会进入。

### 4.3 边界 B1：被导入模板自身的 globals 与 `_module` 快照（真正的粘滞通道）

E3 与 E15B/C 构成完整证据链：

```python
# E15B 精简复现（输出为实际观测）
w_t = env2.get_template("widgets2.html", globals={"request": "R1"})
mod = w_t.module                                  # 首次：构建并固化 _module，body=WIDGET request=R1
env2.get_template("widgets2.html", globals={"request": "R2"})  # L0 命中 → ChainMap 第一层 update
env2.get_template("widgets2.html", globals={"request": "R3"})  # 覆盖层现为 {'request': 'R3'}
str(w_t._module)                                  # 仍是 'WIDGET request=R1'
# 普通父页面 {% import 'widgets2.html' as w %}{{ w }} 三次渲染均输出 [WIDGET request=R1]
```

机理有两层：

1. `w_t.module`（或任何"无名称差"的默认导入）在首次访问时用 `dict(w_t.globals)` 快照构建 `_module`；模板顶层体当场执行，输出事件与 `{% set %}` 导出值固化（E15C：`m.label` 永远是 `R1`）；
2. 后续 `get_template(name, globals=...)` 对缓存 Template 执行的是 `template.globals.update(globals)`（`environment.py:969-970`），只改 ChainMap 第一层映射；既不重建 `_module`，也不重跑顶层。并且当被导入模板自己的 globals 已含 `request` 键后，`_get_default_module(ctx)` 的名称差为空，连旁路都不会触发（E3 中携带 `globals={"req":"G2"}` 的父模板也读到固化的 `G1`）。

这与文档对 `Template.globals` 的警告一致（`docs/api.rst:181-194`）：

> A dict of variables that are available every time the template is rendered … **This should not be modified, as depending on how the template was loaded it may be shared with the environment and other templates.** … Globals are only intended for data that is common to every render of the template. **Specific data should be passed to `render`.**

即：**请求级数据的正确入口是 `render()`；把请求数据塞进共享模板的 `globals=` 属于文档明确不建议的用法**，而 `_module` 快照使该误用在"被导入模板一侧"表现为跨请求陈旧/串值。这不是 Jinja 会在标准 `render` 用法下触发的污染，但属于"传入值污染下一次请求"命题必须标出的实现边界。

补充：若在首次构建 `_module` **之前**就反复以不同 globals 加载同一被导入模板，则每次 `get_template(..., globals=)` 都更新同一覆盖层；直到某次无差导入/`.module` 触发构建时，固化的是**当时最新值**，之后同样粘滞。

### 4.4 边界 B2：名字绑定隔离，但可变对象不隔离

Context 文档明确："Modifications on `parent` must not happen … modifications on `vars` are allowed from generated template code only"（`runtime.py:152-154`）。模板里的 `{% set x = ... %}` 是重新绑定局部/Context 名字，安全；但如果传入的是可变对象并调用其突变方法，Jinja 不会复制对象：

- E10：`env.globals["items"] = []`（共享 list）+ 缓存模块宏 `{% do items.append(v) %}`（启用 `jinja2.ext.do`），两次渲染各调用两次 → Python 侧 list 变为 `['a','b','a','b']`。
- E11：被导入模块顶层 `{% set bag = [] %}`，`bag` 经 `get_exported()` 成为缓存 `TemplateModule.bag`，宏 append 后跨渲染累积——这是**模块级单例状态**，语义上等同于 Python 模块里的全局可变容器。

此外，`with context` 快照是浅拷贝字典：快照里的可变对象与请求上下文共享引用；若 with-context 模块顶层/宏对这些对象做原地突变，同样作用于调用方持有的对象。宏对象若被 `pass_context` 函数、过滤器或用户代码保存到长生命周期容器，其闭包 Context 也会被保活（影响内存与状态可见性），但不会反向修改其他请求的 Context。

### 4.5 执行频率：同一指令在循环/分支中到达多次

import/include 标签在生成代码中就是普通语句，执行次数等于运行时到达次数：

- E12：默认 import 在 `for i in [1,2,3]` 内，因 L1 单例存在，模块顶层全程 1 次（两次渲染后计数仍 1）；每次迭代只是重新取同一个 `_module` 并绑定；
- with-context import 在循环内每次都 `make_module` + 执行顶层：单渲染 3 次、两渲染 6 次（E12）；
- include 默认 with-context 同理每次执行被包含根函数（但不构建 Module）；include without-context 每次只重放 `_body_stream`，顶层不重跑（E6）。

推论：**不要把"每请求/每循环必须执行一次"的副作用放在默认导入模块的顶层**；需要逐请求语义时用 `with context`（接受每次执行的成本）或把逻辑放进宏并由调用方显式传参（首选）。

### 4.6 边界 B3：`_module` 懒发布的并发竞态（已动态复现）

`_get_default_module` 的发布序列是：

```python
if self._module is None:                 # environment.py:1441
    self._module = self.make_module()    # :1442 内部执行整个模板顶层
return self._module
```

无锁。E14 用 8 线程 + `Barrier` 同时访问同一 `Template.module`（顶层 bump 内 `sleep(0.1)` 放大窗口）：

```
top-level executions during racing first access: 8
distinct TemplateModule objects returned: 8 | t._module id: ...
all returned same final cached object: False
```

E16 在 async 环境用 `asyncio.gather` 并发 8 个 `_get_default_module_async()`（顶层 global 为 async 函数并 `await sleep(0.05)`）得到同构结果：8 次顶层执行、8 个不同模块。

后果与边界：

- 冷启动（或 LRU 驱逐后、`cache.clear()` 后）并发首请求可能让导入模板顶层副作用执行多次，并使不同请求中的宏绑定到**不同的 Module/Context 闭包**；若顶层有写外部状态（计数、建连、注册），会产生重复副作用；
- 稳态后 `_module` 已发布，后续访问只读同一对象，竞态消失；
- `LRUCache` 的锁只保护 Template 缓存容器，不覆盖 `Template._module`；`Environment` 本身也不保证多线程 render 的其他共享状态（模板设计上 `Template` 视为不可变、可并发 render，见 `environment.py:1146-1147`），但 `_module` 懒初始化是少数的可变发布点。

实践缓解：进程启动后预热（顺序渲染/访问一次所有常用模板的 `.module` 或执行一次导入），或在应用层加锁；这属于运行时行为，仓库测试未覆盖（缺口 G5）。

### 4.7 缓存失效、环境隔离与测试隔离

- `env.cache.clear()` 丢弃所有 `Template`；此后再次 import 会重新经 loader 加载/编译并重建 `_module`（E18）。注意仍被 Python 变量持有的旧 `Template`/`TemplateModule` 不受影响（GC 前其状态照旧）。
- `cache_size=0` 时 L0 不缓存 Template，每次 `get_template` 都得到新对象，`_module` 自然也每次新建（E18：两次 render 顶层 2 次）——隔离最强但失去导入缓存与编译缓存收益（编译仍受 `Environment._compile`? 实际每次 loader.load 都会 `environment.compile`）。
- `Environment.overlay()` 共享 Template 对象与 `_module`（§2.1），用于测试时换配置但共享缓存；若需要完全隔离的模块状态，应新建 `Environment` 而非 overlay。
- `auto_reload=False` 时缓存命中不检查 `is_up_to_date`（`environment.py:964-966`）；`auto_reload=True`（默认，`environment.py:316`）且 loader 提供 uptodate 时，模板文件变更会重新加载 Template——**新 Template 的 `_module` 为 None，旧模块随旧 Template 被缓存替换/驱逐而释放**；这是开发期热更新与请求间状态重置的机制。

### 4.8 E0：三请求集成模拟（命题的端到端证据）

长生命周期 `Environment` + `DictLoader`，一个页面模板同时使用四种形态：

```jinja
PAGE req={{ req }};
{% import 'widgets.html' as w %}{{ w.badge('A-' ~ req) }};
{% import 'live.html' as live with context %}{{ live.line() }};
{% for item in items %}{% include 'frag.html' %};{% endfor %}
{% include 'static.html' without context %}
```

连续三请求 `(user-1,[i1,i2])`、`(user-2,[i3])`、`(user-3,[])` 实际输出：

```
REQUEST user-1: PAGE req=user-1; widget[A-user-1|g=G|req=HIDDEN; live req=user-1; frag(item=i1, req=user-1);frag(item=i2, req=user-1); STATIC[req=HIDDEN]
REQUEST user-2: PAGE req=user-2; widget[A-user-2|g=G|req=HIDDEN; live req=user-2; frag(item=i3, req=user-2); STATIC[req=HIDDEN]
REQUEST user-3: PAGE req=user-3; widget[A-user-3|g=G|req=HIDDEN; live req=user-3;  STATIC[req=HIDDEN]
side effects after 3 requests: {'default_mod_top': 1, 'nocctx_inc_top': 1}
cache modules: widgets._module= True | static._module= True | live._module= None
```

逐行解读：默认导入宏只拿到显式参数（随请求变）与环境全局 `g=G`，拿不到 render `req`；with-context 宏与上下文 include 片段逐请求/逐迭代看到当前值；无上下文 include 重放首次缓存体；两个缓存模块顶层副作用各 1 次，with-context 模块不落缓存。**在标准 `render()` 用法下，连续渲染之间没有任何请求值泄漏。**

---

## 5. `include` 与 `import` 的上下文差异专题

| 维度 | `include`（默认 with context） | `include ... without context` | `import` / `from`（默认） | `import ... with context` |
|---|---|---|---|---|
| 是否输出被包含/导入模板顶层体 | 是，事件直接流入当前输出 | 是，但输出的是缓存事件列表 | 模块构建时执行，顶层输出进入 `_body_stream`（`{{ m }}`/`str(m)` 可见），指令本身不直接输出 | 同左，模块为当次新建 |
| Context 与调用方关系 | 新 Context，父= `get_all()` 快照 + 帧 locals | 缓存模块构建时的独立 Context（无当前上下文） | 缓存模块独立 Context；仅 globals 名称差旁路 | 新 Module 的 Context，父=快照 + 帧 locals |
| 顶层 `{% set %}` 归属 | 被包含 Context.vars，不外漏（E5） | 固化在 `_module` 导出/事件中 | 登记为 `TemplateModule` 属性，跨请求共享（E11） | 当次 Module 属性，渲染后丢弃 |
| 宏的可用性 | 不可被调用方引用 | 同左（只重放输出） | 模块属性/`from` 别名，可跨渲染复用 | 当次模块属性，宏闭包持有当次快照 |
| 顶层副作用频率 | 每次 include | 每 Template 一次（重放） | 每 Template 的 `_module` 一次（旁路模块另计） | 每语句执行一次 |
| 缓存 | 不经 Module 缓存 | 复用 `_module` | `Template._module` 单例 | 不缓存 |

关于快照机制的两个常见疑问：

1. **循环变量为什么能进 include？** 循环目标在优化编译下是生成函数的 Python 局部（`for l_1_item in ...`），不一定写入 `context.vars`；编译器通过 `dump_local_context(frame)` 把 `{'item': l_1_item}` 作为 `locals` 传给 `new_context`，在共享父字典副本上覆盖（`runtime.py:109-116`）。这正是 `tests/test_imports.py:173-182` `test_context_include_with_overrides`（`{% for item in [1,2,3] %}{% include 'item' %}{% endfor %}` → `123`）与 Jinja 2.1 修复（`docs/templates.rst:1261-1273` 的历史说明）的实现落点。
2. **`with context` 到底"共享"了什么？** `shared=True` 只影响 `new_context` 如何构造父映射（直接用传入 dict 而非 `dict(globals, **vars)`）；由于传入的是 `get_all()` 的结果且有 locals 时会再复制，Context 之间不共享可写的名字表。所谓"带上下文"是**可读快照 + 活跃局部**，不是双向绑定。

---

## 6. 宏参数作用域与闭包归属

### 6.1 编译期：宏是嵌套 Python 函数，参数是普通局部

`CodeGenerator.macro_body`（`compiler.py:610-691`）为每个 `{% macro %}` 生成一个嵌套函数：

```python
def macro(l_0_name, ...):          # compiler.py:661 self.func('macro')(args)
    ...
    if l_0_x is missing:           # compiler.py:670-683：缺参时填默认值或 Undefined
        l_0_x = <默认表达式>
    ...函数体（buffer 累积）...
    return concat(buffer)          # return_buffer_contents(force_unescaped=True)
```

- 参数引用经 `Symbols` 映射为带层级的标识符（`l_<level>_<name>`，`idtracking.py:53-58`）；宏帧是根帧的 `inner()`（`compiler.py:614`），所以宏内对未声明名字的加载会沿符号父链解析到根帧局部（顶层 `{% set %}`、其他顶层宏）或运行时 `context.resolve_or_missing`。
- 特殊参数 `caller` / `kwargs` / `varargs`：若函数体**引用了**这些名字且未在形参中声明，编译器自动追加参数并置 `accesses_caller/kwargs/varargs`（`compiler.py:629-656`）；若用户把 `caller` 显式写进形参列表且不在最后/无默认值，编译期报错（`compiler.py:638-647`）。Jinja 宏签名不支持 Python 的 `*args/**kwargs` 语法（探针中 `{% macro f(a, *args, **kw) %}` 直接 `TemplateSyntaxError: expected token 'name', got '*'`）；变长参数走隐式 `varargs`（tuple）与 `kwargs`（dict），文档见 `docs/templates.rst:908-940`。E9 验证：`f(1, kw_x=9)` → `varargs=() kwargs={'kw_x': 9}`；`f(1,2,3,4,z=5)` → `b=2 varargs=(3,4) kwargs={'z':5}`。
- 宏对象在定义点构造（`compiler.py:693-703`）：

```python
Macro(environment, macro, 'f', ('a', 'b'), catch_kwargs, catch_varargs,
      accesses_caller, context.eval_ctx.autoescape)
```

注意最后一个参数是**定义时刻** `context.eval_ctx.autoescape`，仅作为无 EvalContext 传入时的回退默认值（`runtime.py:686-692`）。

### 6.2 运行期：`Macro.__call__` 的参数装配与 EvalContext 注入

模板中所有调用都编译为 `context.call(callee, ...)`（沙箱环境为 `environment.call(context, ...)`，`compiler.py:1876-1894`）。`Context.call`（`runtime.py:262-308`）识别被 `@pass_eval_context` 标记的 `Macro.__call__`（`runtime.py:694-696` 装饰器设置 `jinja_pass_arg`，`utils.py:55-68, 85-93`），把**调用方当前的 `EvalContext`** 作为首个位置参数注入：

```python
if pass_arg is _PassArg.eval_context:
    args = (__self.eval_ctx,) + args
```

`Macro.__call__`（`runtime.py:696-770`）：

1. 若首参是 `EvalContext`，取其 `autoescape` 作为本次调用的转义模式并剥离（`runtime.py:713-715`）；否则用定义时回退值（直接 Python 调用宏的场景）。这落实了源码注释中的关键语义：**宏是否转义取决于调用点的 escape 模式，而非定义点**（`runtime.py:697-712`）；
2. 按 `self.arguments`（模板声明的形参名顺序）消费位置参数，不足部分从关键字参数弹出，仍缺则填 `missing` 哨兵（`runtime.py:720-738`）；
3. 处理 `caller`（显式形参或 `{% call %}` 前向传递）、`catch_kwargs`（多余关键字打包 dict）、`catch_varargs`（多余位置参数打包 tuple）；出现非法多余 kwarg/位置参数抛 `TypeError`（`runtime.py:745-768`）；
4. `self._invoke(arguments, autoescape)` → 同步环境直接 `self._func(*arguments)` 执行嵌套生成的宏函数，返回值在 `autoescape` 时包 `Markup`（`runtime.py:780-789`）。

E9 中 `f()` 缺必填 `a` 并未在 `Macro` 层报错——`a` 被填 `missing` 传入生成函数，函数体 prologue 的 `if l_0_a is missing: l_0_a = undefined("parameter 'a' was not provided", ...)` 把它变成 `Undefined`；只有对其做强制操作（如输出外的运算）才抛 `UndefinedError`。这与"宏参数默认是 Undefined"的 Jinja 语义一致。

**参数作用域结论**：宏参数是嵌套函数的局部变量，每次调用独立绑定，调用结束即销毁；它们不写入 `Context.vars`，因此不会污染调用方或模块上下文，连续调用同一宏（E1 中 `badge('A-u1')`/`badge('A-u2')`）互不干扰。

### 6.3 闭包归属：宏的自由变量解析到"定义模块的 Context"

这是复用边界中最容易被框架使用者误解的一点。宏函数是在**被导入模板的 `root(context)` 执行期间**定义的嵌套函数；当该 root 经 `TemplateModule.__init__` 被 `list(...)` 耗尽后，宏函数通过 Python 闭包细胞继续持有：

- root 的 `context` 参数 → 即该 `TemplateModule` 的 Context（缓存模块是 L1 单例上下文；with-context 导入是当次快照上下文）；
- root 帧的顶层局部（如顶层 `{% set %}` 编译出的 `l_0_x` 细胞）。

因此宏体内对非参数名字的解析，走的是**定义模块的上下文链**，与"在哪个请求、哪个调用点调用它"无关。E7 直接验证：

- `mod.html` 中 `{% macro m() %}{% include 'inc.html' %}{% endmacro %}`，`inc.html` 引用 `x`；
- 父模板 `{% import 'mod.html' as mod %}{{ mod.m() }}` 并 `render(x="CALLER")` → 输出 `x=NONE`：宏闭包属于缓存的 `mod` 模块上下文（构建时无 `x`），宏内 include 又以该模块 Context 为 `context.get_all()` 来源；
- 同一宏改为 `{% import 'mod.html' as mod with context %}` → 模块在导入语句处用调用方快照（含 `x=CALLER`）构建，宏闭包持有该快照 → 输出 `x=CALLER`。

E17 在 `SandboxedEnvironment` 下重复该矩阵，行为相同（沙箱只拦截属性/方法访问，不改生命周期）。

同一模板内定义并直接调用的宏共享本模板 root 闭包与当前 Context；宏内嵌套宏（`tests/test_imports.py:184-196` 的 `outer/inner` 用例，导出代码见 §3.2 周边）通过 `dump_local_context` 把外层宏参数 `o`、外层宏名 `outer` 等作为 locals 传给宏内的 include，使 `{{ outer("FOO") }}` 路径下 include 的 `o_printer` 能输出 `(FOO)`。

### 6.4 例外：`caller` 块反向闭包到调用方

`{% call mod.wrap() %}...{% endcall %}` 的调用块由 `visit_CallBlock`（`compiler.py:1345-1351`）编译成**调用方帧内的嵌套宏函数**并作为 `caller` 参数前向传入（`visit_Call(..., forward_caller=True)` → `signature(..., {"caller": "caller"})`）。因此被导入宏内部 `{{ caller() }}` 执行的是**调用方作用域的闭包**。E8 验证：缓存模块 `mod3` 的 `wrap` 宏输出 `<w>...</w>`，caller 块内引用父模板顶层 `{% set secret='S' %}` 与 render 变量 `req=R`，输出 `<w>caller sees secret=S and req=R</w>`。

这条边界是双向的：被导入宏不能直接读调用方上下文（除非 with-context 快照或显式传参），但 caller 内容可以读调用方一切；caller 同样受调用方 Context 的查找规则约束。

### 6.5 `pass_context` 注入时的派生上下文

`Context.call` 对 `@pass_context` 函数会在存在 `_loop_vars`/`_block_vars` 时用 `context.derived(...)` 构造派生 Context（`runtime.py:286-293, 310-320`）。`derived` 以 `self.get_all()` 为共享父、`globals=None`（故 `globals_keys=set()`），并复制 blocks。这是过滤器/全局函数拿到"含循环/块局部但不污染原 Context"的上下文的机制；它只影响被调用的 Python 函数，不改变 import/include 指令使用的根 Context。

---

## 7. 对"传入值不得污染下一次请求"的工程判定

### 7.1 安全用法（已被实验锁定）

1. **请求级数据一律 `template.render(request=..., user=...)` 传入**；同一 `Template`/`Environment` 可并发或连续复用，Context 与父字典每次新建（§4.1，E1/E13/E0）。
2. **跨请求共享的只放 `env.globals`**（配置、常量、无状态工具函数）；不要把请求对象放进 `env.globals` 后在请求间改写。
3. **复用宏优先用默认 `{% import %}` + 显式宏参数传值**：宏参数按调用绑定、不共享；缓存模块顶层保持无请求依赖（E1/E9）。
4. 需要宏/片段读取当前上下文时，用 `with context`，并接受其"每语句执行重建"的成本；注意它取得的是语句点快照，且不缓存（E4/E7）。
5. include 默认带上下文即可读循环变量与当前 render 值；`without context` 仅用于**纯静态、无请求依赖**的片段（它实际复用模块事件缓存，E6）。
6. 多线程/async 冷启动场景先预热 `_module`（启动期顺序渲染一次），或对首次导入加应用级锁（§4.6，E14/E16）。
7. 测试隔离用独立 `Environment`（或 `cache_size=0` / `env.cache.clear()`）；不要依赖 `jinja2.clear_caches()` 清模板缓存（§4.7）。

### 7.2 会造成粘滞/串值或重复副作用的反模式

1. 对共享 Environment 中按名缓存的模板反复 `get_template(name, globals={"request": req})`，并让**该模板自身**被 import/`.module` 缓存 → 首个值固化在 `_module`（B1，E3/E15B/C）。若一定要用 globals 传请求数据，应放在**顶层父模板**一侧并依赖名称差旁路（E15A），但更稳妥仍是 `render()`。
2. 在默认导入模块的顶层读写请求级状态、或依赖顶层执行次数做每请求逻辑 → 顶层每 Template 仅一次（§2.2、E1）。
3. 通过共享可变对象（list/dict/Namespace/模块级 `{% set %}` 容器）在模板调用间累积状态 → 跨请求可见且无隔离（B2，E10/E11）；如需每请求状态，用 `render` 传入的对象或宏局部。
4. 在循环内用 `with context` 导入并在顶层产生外部副作用 → 副作用按迭代次数发生（B4，E12）。
5. 把宏/模块对象逃逸到全局容器或长生命周期 Python 对象 → 其闭包 Context 被保活，可能延长请求对象生命周期（功能上不串值，但有内存与意外可见性风险）。

---

## 8. 证据缺口与未验证项

以下为本报告**未直接验证或证据强度有限**之处，按重要性列出，供后续复核：

- **G1（文档与实现的表述出入，已核对但未向上游确认）**：`docs/templates.rst:1252-1254` 称显式加 `with context`/`without context` 后"the current context can be passed to the template and caching is disabled automatically"。实际代码中：
  - import 的 `without context` 与默认裸 import 生成**相同**代码，仍使用 `_module` 缓存（`compiler.py:1106-1107`）；
  - include 的 `without context` 反而**启用** `_module._body_stream` 复用（`compiler.py:1089`）；
  - 只有 `with context` 两条路径确实绕过 `_module` 单例。报告的行为结论以代码+探针为准；该文档措辞是否对应某个旧版本语义、或是否有上游 issue 讨论，**未检索上游历史/issue**（本环境未做网络核对）。
- **G2（仓库测试未覆盖连续渲染隔离）**：`tests/test_imports.py` 的上下文测试（`:27-47`）对每个模板只渲染一次；`test_import_with_globals`（`:101-108`）用两个独立 `from_string` 模板且依赖固定执行顺序；没有测试断言"同一 Template 连续 render 不同参数时默认导入模块不串值"、没有断言"`_module` 快照不随后续 `globals=` 更新"、也没有断言名称差旁路在重复渲染下的行为。本报告 E1–E18 是临时探针（附录 A 提供了核心可复现断言），**尚未转化为仓库回归测试**。
- **G3（并发竞态为放大窗口实验）**：E14/E16 通过在顶层 global 中 `sleep`/`await sleep` 人为拉大 check-then-set 窗口，确证了"无锁发布 + 可重复执行"的代码路径与可能性；但未测量真实模板（无 sleep）下的竞态概率，也未验证生产 WSGI/ASGI 服务器线程模型中的实际触发频率。源码层面 `environment.py:1441-1442` 无同步是确定事实。
- **G4（未做的动态验证）**：
  - `BytecodeCache`（`bccache.py`）只缓存编译后的 code object，理论上不影响 `_module` 生命周期，但未跑带 `FileSystemBytecodeCache` 的探针；
  - `ModuleLoader` 路径仅做了源码阅读 + 全套测试通过（`tests/test_loader.py:201`），未编写针对其 `_module`/连续渲染的专项探针；
  - 未在 Flask / Django / 自研 WSGI 框架的真实请求循环中验证（框架可能在 `render` 之外缓存 Template 或 globals，边界由框架决定）；
  - 仅在 Python 3.12.3 + Linux 验证；项目声明支持 3.10+（`pyproject.toml:107`），未在其他版本运行探针。
- **G5（性能/内存未测量）**：with-context 导入每次重建模块与执行顶层的开销、宏闭包对 Context/请求对象的保活内存、LRU 驱逐与 `_module` 释放的实际时机，均未做基准或内存 profiling；报告只给定性结论。
- **G6（行号与版本漂移）**：所有 `file:line` 基于工作区当前快照（HEAD `5ef7011`，3.2.0.dev）。该克隆的 git 历史为合并快照（`git blame` 对 `environment.py:1419` 等行均归因于合并提交 `5ef7011`），**未能通过 blame/`-S` 定位名称差机制引入的具体上游版本与 PR**；结论适用于当前源码，迁移到 3.1.x 或未来版本前应重新核对 `_get_default_module` 与编译器分支。
- **G7（异步路径仅部分验证）**：E16 验证了 async 下 `_get_default_module_async` 竞态与模块新建；但异步 `{% include %}` 的 `_get_default_module_async()._body_stream` 重放分支（`compiler.py:1082-1087`）、async 宏调用的 EvalContext 路径未写专项探针；`tests/test_async.py` 76 项全绿提供了间接覆盖。
- **G8（自定义 `Context`/`Template` 子类）**：分析基于默认 `Context`/`Template`；`Environment.context_class`/`template_class` 被自定义子类覆写 `new_context`/`_get_default_module` 时，生命周期可能不同，未评估。

---

## 9. 给维护者/使用者的一句话总结

Jinja 的导入系统在设计上把"模板模块"当作**进程内、按模板名缓存的单例模块**（顶层一次执行、宏闭包绑定模块上下文），而把"请求数据"严格放在**每次渲染新建的 Context** 中；二者之间只有一个精心设计的窄桥——默认导入时按"导入方模板 globals 与被导入模板 globals 的键名差"生成一次性旁路模块。标准 `render()` 传参走不到这座桥，因此连续请求天然隔离；`with context` 主动把当次上下文快照接入模块/包含，但不缓存；真正的串值风险只来自把请求级数据误放进共享模板的 `globals=` 并被 `_module` 固化、共享可变对象突变、以及冷启动无锁竞态这三个边界。报告中的 18 组探针与附录脚本为上述判定提供了可复现证据，而 §8 的 G1–G8 是仍需补强的验证与文档项。

---

## 附录 A：核心断言复现脚本

使用仓库虚拟环境运行（脚本只读 `jinja2` 源码与内存模板，不访问网络、不写文件）：

```bash
cd /srv/fb2/morning2011/0156-jinja-12-e10c5008
.venv/bin/python - <<'PY'
from jinja2 import Environment
from jinja2.loaders import DictLoader

# 1) 默认 import：模块顶层只执行一次；render 入参不进入缓存模块；宏参数按调用绑定
top = []
env = Environment(loader=DictLoader({
    "widgets.html": "TOP{{ bump() }}"
                    "{% macro badge(label) %}[{{ label }}|req={{ req | default('HIDDEN') }}]{% endmacro %}",
}))
env.globals["bump"] = lambda: (top.append(1) or "")
page = env.from_string("{% import 'widgets.html' as w %}{{ w.badge('A-' ~ req) }}")
assert page.render(req="u1") == "[A-u1|req=HIDDEN]"
assert page.render(req="u2") == "[A-u2|req=HIDDEN]"
assert len(top) == 1, top
assert env.get_template("widgets.html")._module is not None

# 2) import with context：每次语句执行新建模块，可见当次请求，不写 _module 缓存
top2 = []
env2 = Environment(loader=DictLoader({
    "live.html": "L{{ bump2() }}{% macro line() %}req={{ req }}{% endmacro %}",
}))
env2.globals["bump2"] = lambda: (top2.append(1) or "")
live = env2.from_string("{% import 'live.html' as l with context %}{{ l.line() }}")
assert live.render(req="r1") == "req=r1"
assert live.render(req="r2") == "req=r2"
assert len(top2) == 2
assert env2.get_template("live.html")._module is None

# 3) include with context：set 重绑定不回漏调用方
env3 = Environment(loader=DictLoader({"inc.html": "INC[{{ outer }}]{% set outer = 'INNER' %}"}))
p3 = env3.from_string("{% set outer = 'OUTER' %}{% include 'inc.html' %}AFTER[{{ outer }}]")
assert p3.render() == "INC[OUTER]AFTER[OUTER]", p3.render()

# 4) include without context：缓存 body 重放，顶层一次，看不到 render 变量
top4 = []
env4 = Environment(loader=DictLoader({"static.html": "STATIC{{ bump4() }}[{{ req | default('HIDDEN') }}]"}))
env4.globals["bump4"] = lambda: (top4.append(1) or "")
p4 = env4.from_string("{% include 'static.html' without context %}")
assert p4.render(req="x") == "STATIC[HIDDEN]"
assert p4.render(req="y") == "STATIC[HIDDEN]"
assert len(top4) == 1

# 5) 宏闭包归属：导入宏内 include 解析到定义模块上下文，而非调用方
env5 = Environment(loader=DictLoader({
    "mod.html": "{% macro m() %}{% include 'inc.html' %}{% endmacro %}",
    "inc.html": "x={{ x | default('NONE') }}",
}))
d = env5.from_string("{% import 'mod.html' as mod %}{{ mod.m() }}")
w = env5.from_string("{% import 'mod.html' as mod with context %}{{ mod.m() }}")
assert d.render(x="CALLER") == "x=NONE"
assert w.render(x="CALLER") == "x=CALLER"

# 6) 边界 B1：请求级 globals 传给被导入模板自身 -> 首个值固化在 _module 快照
env6 = Environment(loader=DictLoader({"w.html": "W={{ request | default('NONE') }}"}))
t = env6.get_template("w.html", globals={"request": "R1"})
assert str(t.module).strip() == "W=R1"
env6.get_template("w.html", globals={"request": "R2"})
assert str(t.module).strip() == "W=R1"

print("all appendix assertions passed")
PY
```

本报告撰写时该脚本输出 `all appendix assertions passed`。并发竞态（E14/E16）与三请求集成（E0）探针的代码见对话中的执行记录；如需固化为仓库测试，建议新增 `tests/test_import_context_lifecycle.py`，覆盖 G2 列出的四个断言方向。

---

## 附录 B：关键源码索引

| 主题 | 位置 |
|---|---|
| 指令上下文标志解析与默认值 | `src/jinja2/parser.py:329-400` |
| `include` 代码生成（with/without/async 三分支） | `src/jinja2/compiler.py:1036-1092` |
| `import`/`from` 公共模块路径 | `src/jinja2/compiler.py:1094-1107` |
| `{% import as %}` 代码生成 | `src/jinja2/compiler.py:1109-1118` |
| `{% from import %}` 代码生成 | `src/jinja2/compiler.py:1120-1173` |
| 宏函数体与参数/默认值/特殊参数 | `src/jinja2/compiler.py:610-691` |
| `Macro(...)` 构造代码 | `src/jinja2/compiler.py:693-703` |
| 顶层宏导出登记 | `src/jinja2/compiler.py:1335-1343` |
| 调用点 `context.call(...)` 包装 | `src/jinja2/compiler.py:1876-1894` |
| 帧局部快照 `dump_local_context` | `src/jinja2/compiler.py:712-717`；`src/jinja2/idtracking.py:145-156` |
| `new_context` 的 shared/locals 语义 | `src/jinja2/runtime.py:93-119` |
| `Context` 结构与查找 | `src/jinja2/runtime.py:145-245` |
| `get_exported` / `get_all` / `derived` | `src/jinja2/runtime.py:247-320` |
| `Context.call` 与 pass_arg 注入 | `src/jinja2/runtime.py:262-308`；`src/jinja2/utils.py:38-93` |
| `Macro` 运行时参数装配与调用 | `src/jinja2/runtime.py:662-793` |
| 模板缓存键与命中 globals 更新 | `src/jinja2/environment.py:956-978` |
| `get_template` / `from_string` / `make_globals` | `src/jinja2/environment.py:981-1130` |
| `Template.render` / `new_context` / `make_module` | `src/jinja2/environment.py:1272-1399` |
| `_get_default_module` 名称差旁路与 `_module` 单例 | `src/jinja2/environment.py:1419-1474` |
| `TemplateModule` 一次性执行与导出拷贝 | `src/jinja2/environment.py:1511-1548` |
| 缓存容量工厂 / `LRUCache` 锁 | `src/jinja2/environment.py:83-106`；`src/jinja2/utils.py:432-530` |
| `clear_caches` 范围 | `src/jinja2/utils.py:127-137` |
| `ModuleLoader` 预编译模块 | `src/jinja2/loaders.py:612-690` |
| 官方文档：Import 缓存与可见性 | `docs/templates.rst:1183-1273` |
| 官方文档：`Template.globals` 使用边界 | `docs/api.rst:178-196` |
| 既有相关测试 | `tests/test_imports.py:27-47, 101-132, 173-205`；`tests/test_loader.py:201` |
