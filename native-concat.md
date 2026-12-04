# 同一模板双出口（HTML / 原生对象）与同步转异步迁移评估

> 适用代码：本仓库 Jinja2 3.2.0.dev（`src/jinja2/`）。所有结论均以源码行号与可复现实验为据，实验脚本在仓库外 `/tmp/jinja-probe/`，未改动任何源码。基线：`pytest tests/` 911 项全通过。

## 0. 结论速览（TL;DR）

**不能只靠“替换模板环境（env）”这一个动作同时满足全部要求。** 环境类确实是两条渲染路径的总开关，但开关同时改变了**编译期代码生成**，而不仅是运行期的拼接函数：

- `Environment`（展示路径）由 `CodeGenerator` 在每个输出节点外包 `str(...)` / `escape(...)`，再由 `concat = "".join` 收口，产出必然是 `str`，转义是编译进字节码的硬保证。
- `NativeEnvironment`（计算路径）换成 `NativeCodeGenerator`，**不包** `str/escape`，由 `native_concat` 收口，单节点原样返回（保类型、保身份），多节点拼成字符串后再尝试 `ast.literal_eval`。

因此“同一份模板源文本 + 同一套宏”可以被两个环境**各自编译、分别复用**（源、宏、过滤器、加载器可共用），但**同一个已编译 `Template` 对象、同一份字节码缓存不能跨环境共用**——后者已被实测证明会直接产生错误结果甚至崩溃（§4）。更关键的是，原生路径在结构上**主动关闭了转义**，即使给 `NativeEnvironment(autoescape=True)` 也不会转义（§5），所以“原生值直出”与“HTML 转义保证”是两条互斥的责任链，必须在入口处分工，不能指望一个环境两头兑现。

迁移可行形态：**两个环境、同源双编译，入口分流**；异步迁移需要以 `enable_async=True` **重新编译**（字节码本身不同），并改走 `render_async` / `generate_async`。同时需要为本仓库现状补三类约束/修复（§7、§9）。

---

## 1. 需求拆解与判定标准

服务端的诉求可拆成四条可检验的性质：

| 编号 | 诉求 | 判定标准 |
|---|---|---|
| R1 | 同一模板/宏既能出 HTML 又能出原生对象 | 源文本、宏、过滤器可复用；两个出口各自正确 |
| R2 | 计算接口保留业务值的**类型**与必要的**对象身份** | `render()` 返回原始对象，`result is 入参对象` 成立，`type()` 不被收窄 |
| R3 | 展示接口保留原有**转义保证** | 含 `<`、`"` 等的字符串输出被实体化；`Markup` 可信边界不被绕过 |
| R4 | 排版调整/输出方式变化不得**悄悄改变接口含义** | 空白控制、`trim_blocks`、流式 vs 一次性、sync vs async 不应在无感知下改变返回类型/转义/完整性 |

此外还有迁移诉求 R5：同步调用迁异步。

---

## 2. 责任边界：编译 → 嵌套合成 → 最终返回，三段各管什么

这是判断“能不能只换环境”的关键。Jinja 的语义不是在最后一步才决定的，而是**编译期就写死在生成代码里**。

### 2.1 编译期：`CodeGenerator` vs `NativeCodeGenerator`（语义真正分叉点）

普通 `Environment` 对 `{{ x }}` 的代码生成（`compiler.py:1470-1495`，`_output_child_pre`）：

```python
if frame.eval_ctx.volatile:
    self.write("(escape if context.eval_ctx.autoescape else str)(")
elif frame.eval_ctx.autoescape:
    self.write("escape(")
else:
    self.write("str(")
```

实测编译产物（`Environment(autoescape=True)`）：`yield escape((... l_0_x ...))`；`autoescape=False`：`yield str((...))`。
默认 finalize 也是 `str(value)`（`compiler.py:1384-1390`）。**字符串化与转义在字节码层就被强制**，运行期无法回退成原生对象。

`NativeCodeGenerator`（`nativetypes.py:50-86`）把这三处全部覆盖：

- `_default_finalize` 改为恒等 `return value`（`nativetypes.py:55-57`），不再 `str`；
- `_output_child_pre/_post` **只**处理 finalize 包裹，**完全不写 `escape/str`**（`nativetypes.py:75-86`）。

实测同一源 `{{ x }}` 的原生编译产物：`yield (undefined(...) if l_0_x is missing else l_0_x)`——裸值直出。即便 `NativeEnvironment(autoescape=True)`，产物依旧没有 `escape(`（实验 probe2/probe9：原生环境对 `"<i>"` 输出原始 `'<i>'` 而非 `'&lt;i&gt;'`）。

> 含义：`autoescape` 这个开关在原生代码生成器里被结构性绕过。R3（转义）与 R2（裸值）在**编译期就是二选一**，不是运行期配置能调和的。

### 2.2 嵌套片段合成：宏、块、include、import

- **宏**：`macro_body` 把宏体写入 buffer，`return_buffer_contents(..., force_unescaped=True)`（`compiler.py:687`）——宏体**永远不强制转义**返回。运行期 `Macro._invoke`（`runtime.py:780-789`）/ `_async_invoke`（`runtime.py:772-778`）再按**调用点**的 autoescape 决定是否包一层 `Markup(...)`。
- **块引用 `self.b()`**：`BlockReference.__call__`（`runtime.py:379-391`）用 `environment.concat` 收口，autoescape 时包 `Markup`。
- **include**：`compiler.py:1068-1089`，带上下文时直接 `for event in template.root_render_func(...)` 把子模板**逐事件**并入当前流；不带上下文走 `_get_default_module()._body_stream`。
- **import / from import**：`compiler.py:1094-1107`，经 `make_module(_async)` / `_get_default_module(_async)` 生成 `TemplateModule`，导出宏与变量。

这些合成路径都只是“搬运上游产出的事件”，**不改变单个事件的类型**。因此原生环境里宏/块/include 同样能透传对象身份（实验 probe4：宏、嵌套宏、块、include 单对象均 `is` 成立）。但一旦片段被 `Markup(...)` 或 `concat("".join)` 收口，就退化为字符串、身份丢失——合成方式本身参与决定最终语义（见 §5、§6）。

### 2.3 最终返回：两个 `concat` 的收口规则不同

- 展示：`Environment.concat = "".join`（`environment.py:287`），要求所有事件已是字符串，返回类型恒为 `str`（空模板为 `""`）。
- 计算：`native_concat`（`nativetypes.py:16-47`）：
  - 取前两个值 `islice(values, 2)`；空流返回 `None`；
  - **仅一个值且不是 `str` → 原样返回**（这是保类型/保身份的唯一窗口，`nativetypes.py:30-33`）；
  - 多值 → `"".join(str(v) ...)` 拼成字符串，再 `ast.literal_eval`：能解析成字面量就返回解析后的原生类型，否则返回该字符串（`nativetypes.py:34-47`）。

`NativeTemplate.render` 用 `environment_class.concat(...)` 收口（`nativetypes.py:98-112`）。

**三段责任链小结**：编译期决定“事件是裸值还是字符串/转义值”；嵌套合成只透传或按调用点包 `Markup`；最终 concat 决定“裸值保身份”还是“字面量重建/字符串化”。换环境会同时替换第 1 段的代码生成器和第 3 段的 concat，所以它不是可插拔的运行期策略，而是一整条不同的流水线。

---

## 3. 哪些可以安全共用（R1 中真正可复用的部分）

实测与源码共同支持以下复用：

1. **模板源文本、宏定义、`{% macro %}`/`{% block %}` 结构**：同一份 `.j2` 源可被两个环境分别 `from_string` / `get_template` 编译。宏在原生环境同样支持原生类型（`CHANGES.rst:142` “Add support for native types in macros”，实验 probe4/probe18）。
2. **过滤器、测试、全局函数、扩展、加载器（loader）实例**：这些挂在 env 上，可对两个 env 注入同一套 callable。原生路径下返回非字符串对象的自定义过滤器能保身份（probe18：`{{ x|identity }}` 返回 `x is 入参`）。
3. **`SandboxedEnvironment + NativeEnvironment` 组合**：文档支持的多继承（`docs/nativetypes.rst:64-67`）。实测 MRO 为 `Sandboxed → Native → Environment`，`code_generator_class=NativeCodeGenerator`、`concat=native_concat`，沙箱拦截仍生效（probe27：访问 `__mro__` 抛 `SecurityError`，不安全属性返回 `Undefined`）。计算接口若处理不可信模板，应以此为基线。
4. **上下文变量与 `{% set %}` 赋值**：模板内部变量在两类环境中都保原生对象（probe18），类型只在“输出节点”才被处理。
5. **overlay 保类**：`NativeEnvironment.overlay()` 仍返回 `NativeEnvironment`，保留原生代码生成器与 `native_concat`（probe15，`environment.py:387-456`）。

**复用的正确粒度是“源与可调用资产”，不是“已编译产物”。**

---

## 4. 哪些不能共用：同一份编译产物跨环境（含字节码缓存）

这是“只换 env”最危险的误区，有两类硬冲突。

### 4.1 `Template` 对象与 env 一一绑定

`Template.from_code` 在 `exec(code, namespace)` 时把具体 env 注入模块全局（`environment.py:1213-1228`），生成函数默认参数 `environment=environment`（`compiler.py:841,869`）。一个 `Template` 实例只持有一个 `environment`（`environment.py:1252`，实测 `nt.environment is nenv` 为真）。**不存在“一个编译模板挂两个环境”的运行期开关**；要双出口必须编译两次，得到两个 `Template`。

### 4.2 字节码缓存键不含环境维度，跨环境串用会出错/崩溃

`BytecodeCache.get_cache_key` 只用 `name + filename` 做哈希，`get_bucket` 再用源文本 checksum 判新旧（`bccache.py:150-177`）；`BaseLoader.load` 命中 bucket.code 就直接 `from_code`，**完全不区分环境类、也不区分 sync/async**（`loaders.py:130-149`）。实测（probe7、probe8，共享同一 `BytecodeCache` 与同名模板）：

- 原生 env 复用 HTML env 缓存的字节码：`{{ x }}` 对 `x=5` 返回 `5`（`int`）而非 `'5'`（`str`）——展示语义被静默换成计算语义；
- 反向（HTML env 复用原生字节码）：直接 `TypeError: sequence item 0: expected str instance, int found`——`"".join` 收到裸 `int` 崩溃；
- async env 复用 sync 字节码：`TypeError: 'async for' requires an object with __aiter__ method, got generator`。

> 对 R4 的直接威胁：模板排版不变、源 checksum 不变，仅因两个服务共用一个 bccache 目录/后端，返回类型或可用性就会漂移，且无任何告警。
>
> **约束（需新增）**：计算环境与展示环境、sync 与 async 环境**不得共享 `BytecodeCache` 命名空间**。要么各用独立 cache 实例/目录，要么在自定义 `get_cache_key` 中加入环境判别（如 `native`/`html`、`sync`/`async` 前缀）。模板 LRU `Environment.cache` 是 env 实例私有的（`environment.py:358`），天然隔离，无此问题；风险只在外部 bccache。

---

## 5. 互斥要求：原生裸值 vs HTML 转义（R2 与 R3 的正面冲突）

### 5.1 原生路径不转义，`autoescape=True` 也救不回来

`NativeCodeGenerator` 不生成 `escape(`（§2.1）。实测 `NativeEnvironment(autoescape=True)`：

- 单值 `{{ x }}`，`x="<i>"` → 原样 `'<i>'`（probe5、probe15），不转义；
- 宏路径更危险：`Macro._invoke` 在 autoescape 时把**未转义**的裸字符串包成 `Markup`（`runtime.py:786-787`）。实测 `{% macro f(x) %}{{ x }}{% endmacro %}{{ f(x) }}` 对 `x="<img src=x onerror=...>"` 返回 `Markup('<img ...>')`（probe21/probe22，sync 与 async 复现一致）。`Markup` 是“已安全”的可信标记，把它再喂回 HTML 环境 `{{ v }}` 时**不会二次转义**，原始标签直接进页面（probe22 实测输出未转义 `<div><img ...></div>`）。

这是 R2 与 R3 不可兼得的根因：要保对象身份就不能在输出点做字符串转义；而把未转义内容标成 `Markup` 等于伪造了“已消毒”凭证。

### 5.2 责任划分原则（入口分工，而非环境内妥协）

- **计算入口（NativeEnvironment）**：职责是“如实回传业务对象”。它**不得承担 HTML 消毒职责**，其产物在安全语义上应被视为**不可信数据**。默认 `autoescape=False`，不要给原生 env 开 autoescape 并误以为有保护——开了也不转义，反而在宏/块处产生“未转义却标 Markup”的矛盾值（§5.1）。
- **展示入口（Environment, autoescape 按模板名解析）**：唯一的转义责任点。原生计算结果若要进入 HTML，必须作为**普通数据**经展示环境的输出节点 `{{ v }}`，由编译期 `escape()` 实体化（probe9 实测：原生字符串 `"<script>..."` 进 HTML env 后被正确转义）。**严禁**把原生 env 产出的 `Markup` 直接当可信 HTML 透传。
- 若某业务值确属“受信 HTML 片段”，其可信认定只能在展示侧通过显式、可审计的机制（受控的 `|safe` / 白名单 sanitizer）授予，不能由计算路径隐式授予。

### 5.3 兼容边界清单（什么会丢语义，什么不会）

| 场景 | 原生 env 结果 | 身份/类型 | 说明 |
|---|---|---|---|
| 模板只有一个输出节点 `{{ x }}` | 原对象 | **保类型保身份** | `native_concat` 单值分支 `nativetypes.py:30-33` |
| 任意前后文本/空白/多节点 `a{{ x }}`、` {{ x }} ` | `str` | 身份丢失 | 进入多值拼接 + literal_eval 分支 |
| 多节点拼成像字面量 `[1, 2]`、`('a','b')` | 解析出的 list/tuple/int/bool | **新建对象，非原身份** | literal_eval 重建，`test_nativetypes.py:142-147` |
| 宏/块/include 内单对象回传 | 原对象 | 保身份 | probe4 |
| `self.b()`、宏在 autoescape 下 | `Markup`/`str` | 身份丢失 | `runtime.py:374-389, 786-787` |
| `|e`/`|forceescape`/`|tojson` | `Markup`（tojson 单值时甚至被 literal_eval 成 dict，probe9） | 类型改变 | 这些过滤器本就为文本设计 |
| 空模板/纯注释 | `None` | — | 原生返回 `None`，HTML 返回 `''`（probe20） |

---

## 6. R4 专章：排版与输出方式如何“悄悄改变含义”

### 6.1 排版微调即可改变返回类型（计算接口的固有不稳定性）

`native_concat` 的单值/多值判定对空白极度敏感（probe17）：

| 源 | 返回 | 类型 |
|---|---|---|
| `{{ x }}` | `5` | int |
| ` {{ x }}` | `' 5'` | str |
| `pre{{ x }}` | `'pre5'` | str |
| `'{{ a }}', 'data', '{{ b }}'` | `('1','data','2')` | tuple |
| 同上加一个前导空格 | `" '1', ..."` | str |

`trim_blocks` / `lstrip_blocks` / `keep_trailing_newline` / `{%- -%}` 都改变 `TemplateData` 空白，从而改变节点数与 literal_eval 成败。**模板的“纯排版”改动在 HTML 路径只影响观感，在原生路径却可能改变返回类型。** 这是现有实现的既定行为（`test_nativetypes.py:169-173` 也固化了前导空格返回字符串的行为），无法在不破坏原生设计的前提下消除。

> **约束（需新增，落实 R4）**：计算接口的模板应遵守“单输出节点”约定——整个模板最终只 yield 一个业务值，不夹带装饰文本/空白；在接口契约与代码评审中把它作为硬性规范。对返回类型有要求的调用方，应在入口对 `type(result)` 做断言/校验，而不是隐式假定。

### 6.2 流式 vs 一次性：异常可见性与结果完整性的本质差异

- **一次性返回** `render` / `render_async`：内部把整个生成器物化后再交 concat。
  - 展示：`render` 同步迭代（`environment.py:1287-1292`）；async 用列表推导 `[n async for n in ...]`（`environment.py:1310-1313`；原生 `nativetypes.py:122-125`）。
  - 任何节点抛错都会在**返回前**传播，调用方要么拿到完整结果、要么拿到异常，**不存在“半成品”**；但也意味着无法先消费部分输出，长模板/大结果需全部缓冲。
- **逐段交付** `generate` / `generate_async`：逐事件产出。
  - 实测（probe5/probe28）模板 `a{{ boom() }}b` 在第 2 个事件抛错时，`'a'` 已经交付，随后才抛 `Boom`。即**异常可见得更早、定位更直接，但结果完整性由消费方承担**——已发出的片段收不回，必须自己处理“部分结果 + 失败”。
  - async 版用 `aclosing` 保证生成器被正确关闭（`environment.py:1360-1367`），避免资源泄漏。

结论：**计算接口要“要么全对、要么全失败”的事务语义，应只用一次性 `render(_async)` + 单节点契约；流式只适合展示侧大页面推送，且文档需明确“出错前内容可能已发出”。**

### 6.3 流式 API 在原生路径的字符串假设（现状缺陷）

`TemplateStream` 与 `TemplateModule` 是按“事件皆字符串”设计的，原生对象会击穿这些假设（实测）：

- `TemplateStream.enable_buffering()` 内部 `concat(buf)`（`environment.py:1630-1647`，`"".join`）对原生对象抛 `TypeError`（probe28）；`dump(..., encoding=...)` 对非字符串调 `.encode` 同样会失败（`environment.py:1612`）。
- `TemplateModule.__str__` / `__html__` 硬编码字符串 `concat(self._body_stream)`（`environment.py:1537-1541`），原生对象入流即 `TypeError`（probe24/probe26）。
- `native_concat` 对**非 generator 的迭代器**存在 head 丢失隐患：`isinstance(values, GeneratorType)` 才把 `islice` 取出的前两个值 `chain` 回去（`nativetypes.py:35-37`）。传 `iter(list)` 这类 list_iterator 时，前两个值被消费后不会接回，多值拼接结果变空字符串（probe13/probe14 实测 `native_concat(iter([Markup('1'),Markup('2')])) == ''`）。当前 `render_async` 传的是 list 字面量、`render` 传的是 generator，两条主路径恰好绕过，但任何把 `generate()` 产出转 `iter(...)` 再自行 concat 的用法都会触发。

> **结论**：原生计算不要使用 `stream()`/`enable_buffering`/`dump`，也不要依赖 `TemplateModule` 的字符串化；这些是展示专用设施。建议（§9）将 native 与 string 的 stream/module 字符串假设显式隔离，或修正 `native_concat` 的迭代器判定（用 `itertools.chain` 无条件接回 head，而非仅对 `GeneratorType`）。

---

## 7. 同步 → 异步迁移（R5）

### 7.1 异步是编译期属性，不是运行期开关

`enable_async` 进入 `Environment.is_async`（`environment.py:368`），代码生成器在大量位置据此产出不同字节码（`compiler.py:604-605` `choose_async`，以及 832、972、1076、1205、1300、1747、1879 等）：`def`→`async def`、`for`→`async for`、调用/取值/过滤器外包 `(await auto_await(...))`。实测同源模板 sync 产物无 `await`、async 产物有 `await`（probe29）。**迁移必须以 `enable_async=True` 重新编译，旧字节码不可复用**（并遵守 §4.2 的缓存隔离）。

### 7.2 调用入口变化

- 改用 `await template.render_async(...)` 与 `async for x in template.generate_async(...)`；在非 async 环境调用它们会显式 `RuntimeError`（`environment.py:1303-1306`、`nativetypes.py:115-118`）。
- 异步函数/可等待对象只有在 async 编译下才会被 `auto_await` 自动 `await`（`async_utils.py:62-70`）。sync 环境里模板调用 async callable 只会拿到未 await 的 coroutine（probe29，伴随 `coroutine was never awaited` 警告）——迁移后这一行为才正确。
- 带 `@async_variant` 的内置过滤器（join/map/first/unique/slice/groupby/...）按 `environment.is_async` 自动选同步/异步实现（`async_utils.py:15-56`），自定义过滤器若要在 async 中用，应提供 async 变体或本身为 async 函数。
- 宏在 async 下经 `Macro._async_invoke`（`runtime.py:772-778`）；块/include/extends 的 async 生成器都有 `aclose` 收口。
- `Template.module` 在 async 下不可用，改用 `make_module_async` / `_get_default_module_async`（`environment.py:1432-1458`）。

### 7.3 现状不一致（迁移前需修，否则 R4 受损）

普通 `Template.render` 在 `is_async` 时会 `asyncio.run(self.render_async(...))` 兜底（`environment.py:1282-1285`，有测试 `tests/test_async.py:42-52` 覆盖）；**但 `NativeTemplate.render` 覆盖了该方法且没有这个兜底**（`nativetypes.py:98-112`），对 async 原生模板调同步 `render()` 直接 `TypeError: 'async_generator' object is not iterable`（probe20）。同文件里 `NativeTemplate.generate` 又是继承来的、能 `asyncio.run` 正常工作，行为自相矛盾。

> **建议（需新增/修复）**：让 `NativeTemplate.render` 与基类对齐——`is_async` 时 `return asyncio.run(self.render_async(...))`。迁移期保留同步入口的代码才不会在计算接口上踩空。

---

## 8. 目标架构建议：双环境、同源双编译、入口分流

```
                        共享资产（可复用）
        模板源/宏 (.j2) · 过滤器/测试/全局 · 扩展 · loader
                                  │
        ┌─────────────────────────┴──────────────────────────┐
        │ 各自编译（Template 与 env 1:1 绑定，禁止共用字节码缓存）│
        ▼                                                      ▼
 NativeEnvironment(enable_async=…)            Environment(autoescape=按名解析, enable_async=…)
 NativeCodeGenerator（裸值，不转义）           CodeGenerator（编译期 escape/str）
 native_concat（单值保身份/多值 literal_eval）  "".join（恒 str）
        │                                                      │
  计算入口 compute_*()                                 展示入口 render_html_*()
  - 单输出节点契约（§6.1）                              - 唯一转义责任点（§5.2）
  - 一次性 render(_async)，事务语义                     - 可流式 generate(_async)，接受部分语义
  - 产物视为“不可信数据”                                - 原生结果作为普通变量进入，由 {{ }} 转义
  - 入口做 type/身份断言                                - 受信 HTML 仅经显式 |safe/sanitizer
```

落地要点：

1. **两个独立 env 实例**（不可信模板场景计算侧用 `SandboxedNativeEnvironment`），各自独立的 `Environment.cache` 与**命名空间隔离的 `BytecodeCache`**（§4.2）。
2. **源与宏共用、编译两次**；不要试图在运行期把一个 `Template` 切换到另一个 env。
3. **入口函数显式分工并命名区分**（如 `compute_*` vs `render_html_*`），让“返回原生对象”与“返回安全 HTML”在调用边界一目了然，杜绝把原生 `Markup` 当可信 HTML（§5.1）。
4. 计算模板遵守**单节点契约**并在入口校验类型；展示模板保留 autoescape，不依赖计算侧消毒。
5. 异步迁移以 `enable_async=True` 重编译，统一走 `*_async` 方法，并先修 §7.3 的 `NativeTemplate.render` 兜底。

---

## 9. 现有保证 vs 需新增的约束（汇总，便于排期）

### 9.1 源码已提供的现有保证（可依赖，勿重复造轮子）

- 编译期转义/字符串化：`CodeGenerator._output_child_pre`（`compiler.py:1470-1495`）、默认 finalize `str`（`compiler.py:1384-1390`）。
- 原生单值保类型保身份、空流返回 `None`、多值 literal_eval：`native_concat`（`nativetypes.py:16-47`），行为由 `tests/test_nativetypes.py` 29 项固化。
- 宏/块按**调用点** autoescape 决定 `Markup` 包装：`runtime.py:694-789`、`379-391`。
- async 生成器关闭与资源清理：`aclosing`（`environment.py:1360-1367`）、compiler 各 `finally: await gen.aclose()`。
- 沙箱与原生可组合且沙箱仍生效：`docs/nativetypes.rst:64-67` + probe27。
- overlay 保留环境子类与配置：`environment.py:387-456` + probe15。
- 普通 `Template.render` 的 async `asyncio.run` 兜底：`environment.py:1282-1285`。

### 9.2 需新增的约束 / 应修复的现状问题

| # | 事项 | 性质 | 依据 |
|---|---|---|---|
| C1 | 计算/展示、sync/async 环境的 **BytecodeCache 命名空间隔离**（或 cache key 加环境前缀） | 新增约束（否则静默串义/崩溃） | `bccache.py:150-177`、`loaders.py:130-149`、probe7/8 |
| C2 | 计算模板**单输出节点契约** + 入口 `type()` 断言，排版改动纳入评审 | 新增约束（落实 R4） | `nativetypes.py:30-47`、probe17 |
| C3 | 原生 env 产物按**不可信数据**处理；禁止把原生 `Markup` 当可信 HTML 透传；受信 HTML 仅展示侧显式授予 | 新增安全约束 | `runtime.py:786-787`、probe21/22 |
| C4 | 计算接口只用一次性 `render(_async)` 取事务语义；流式仅限展示并文档化“部分结果”语义 | 新增使用约束 | probe5/28、`environment.py:1317-1367` |
| C5 | 原生路径**禁用** `stream/enable_buffering/dump` 与 `TemplateModule` 字符串化 | 现状缺陷规避 | `environment.py:1537-1541,1630-1647`、probe24/26/28 |
| C6 | 修 `native_concat` 对非 generator 迭代器的 head 丢失（无条件 `chain(head, values)`） | 建议代码修复 | `nativetypes.py:35-37`、probe13/14 |
| C7 | 修 `NativeTemplate.render` 缺 `is_async` 的 `asyncio.run` 兜底，与基类对齐 | 建议代码修复（异步迁移前置） | `nativetypes.py:98-112` vs `environment.py:1282-1285`、probe20 |
| C8 | 不要给 `NativeEnvironment` 开 autoescape 当作安全手段；如开，需知晓宏/块产生“未转义 Markup” | 文档/约束 | probe5/21/23 |

---

## 10. 一句话总结

环境类是“整条编译—合成—返回流水线”的选择器，而非可热替换的运行期策略：**源、宏、过滤器可以两个环境共享，但编译产物、字节码缓存、转义责任不能共享**。满足 R1–R5 的稳妥方案是“同源双编译 + 入口分工 + 缓存隔离 + 单节点契约 + 异步重编译”，并在迁移前补齐 C1–C8（尤其 C1 缓存串用、C3 伪 Markup、C7 原生同步渲染兜底三项会直接造成线上错误或安全问题）。
