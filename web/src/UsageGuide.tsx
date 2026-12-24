const sections = [
  {
    title: "策略管理", href: "#rules",
    description: "配置自动优选的候选模型、任务等级与目标模型，以及决策失败时的最终默认模型。虚拟 Key 启用自动优选后绑定一项策略；候选模型必须在该 Key 的授权服务商范围内可用。",
  },
  {
    title: "上游服务商", href: "#providers", managed: true,
    description: "添加或编辑业务上游的地址、API Key、启用状态及模型白名单。白名单为空时不额外限制模型；服务商 Key 只用于服务端向上游发起请求。",
  },
  {
    title: "模型名单及映射", href: "#models",
    description: "维护客户端模型名称与上游模型名称的对应关系。映射按厂商类型共享；客户端目录展示客户端模型名，不展示服务商前缀。",
  },
  {
    title: "虚拟 API Key", href: "#keys", managed: true,
    description: "创建客户端凭证，选择授权服务商和目录展示模型；需要自动优选时绑定策略。也可在列表中查看套餐、重置额度及处理待核账记录。勾选“模型 · 服务商”会同时保存展示项和连接。自动优选也可附加直连模型，不改变策略候选。",
  },
  {
    title: "套餐额度", href: "#quota", managed: true,
    description: "管理套餐的 5 小时、7 天额度和模型计费价格，并在明确确认后启用全局额度拦截。到虚拟 API Key 页面为凭证分配套餐或查看额度；新周期从首次正额度消耗结算时开始。",
  },
  {
    title: "使用统计", href: "#usage",
    description: "管理模式下按时间、虚拟 Key、模型和状态筛选请求，查看 Token 用量、估算费用及请求明细。费用是按价格快照计算的估算值，不等同于实际额度扣费；缺少价格或用量时不会凭空补零。",
  },
  {
    title: "决策模型设置", href: "#fallback",
    description: "配置 Jev 和备用分类模型的连接，调整各任务等级的职责。Jev 不可用时由备用模型判断；两者均失败时使用策略的最终默认模型。连接测试或真实分类可能产生外部调用和费用。",
  },
  {
    title: "运行记录", href: "#observability",
    description: "管理模式下查看分类来源、所选模型、耗时、失败原因及运行状态，用于排查决策和请求问题。完成一次决策不代表业务上游请求一定成功；记录默认不保存完整提示词。",
  },
  {
    title: "API 设置", href: "#integration", managed: true,
    description: "生成、轮换或撤销外部集成专用 Token，用于查询虚拟 Key、使用统计、套餐和重置额度。管理凭证和读取已有虚拟 Key 明文是两项独立权限，须在生成或轮换前分别勾选。",
  },
  {
    title: "系统更新", href: "#updates", managed: true,
    description: "检查正式发布版本，查看更新任务和服务恢复状态。升级须由管理员明确确认，可能中断请求并要求重新登录；请在执行前确认更新页面展示的风险。",
  },
  {
    title: "路由试验台", href: "#overview",
    description: "选择策略并输入任务，预览任务等级、目标模型及决策过程；可选择仅模拟分类以避免调用分类服务。试验台只预览路由，不向业务上游发送模型请求。",
  },
];

export default function UsageGuide({ managed }: { managed: boolean }) {
  return <div className="usage-guide">
    <div className="page-title">
      <div>
        <p className="breadcrumb">Auto LLM / 帮助</p>
        <h1>使用说明</h1>
        <p>按菜单了解配置、调用与排查的用途和注意事项。</p>
      </div>
    </div>
    <section className="panel guide-intro" aria-labelledby="guide-start-title">
      <h2 id="guide-start-title">开始使用</h2>
      <p>先配置上游服务商和模型映射，再设置策略、创建虚拟 API Key；客户端使用虚拟 Key 访问模型服务。需要限制消费时，再配置套餐额度。</p>
      <p>{managed ? "当前为管理模式。管理页面受登录会话保护；虚拟 Key、上游 Key 和集成 Token 的用途不同，不能互换。" : "当前为 Demo 模式，没有管理鉴权，业务响应为模拟；部分管理功能仅在管理模式提供。"}</p>
    </section>
    <section className="panel guide-menu" aria-labelledby="guide-menu-title">
      <div className="section-heading"><h2 id="guide-menu-title">菜单功能</h2><span>点击名称前往对应页面</span></div>
      <dl>
        {sections.filter((item) => managed || !item.managed).map((item) => <div key={item.href}>
          <dt><a href={item.href}>{item.title}</a></dt>
          <dd>{item.description}</dd>
        </div>)}
      </dl>
    </section>
  </div>;
}
