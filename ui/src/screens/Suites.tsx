import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import type { SuiteDetail, SuiteSummary } from "../api/types";
import { suitePath, useCatalog, useResource } from "../lib/api";
import { go, href } from "../lib/router";
import { Icon } from "../components/Icon";
import { Unavailable } from "../components/Unavailable";

const pct = (v: number | null | undefined) => (typeof v === "number" ? `${(v * 100).toFixed(1)}%` : "—");
const ci = (iv: readonly [unknown, unknown] | null | undefined) =>
  iv && typeof iv[0] === "number" && typeof iv[1] === "number"
    ? `[${(iv[0] * 100).toFixed(1)}%, ${(iv[1] * 100).toFixed(1)}%]`
    : "—";
const usd = (v: number | null | undefined) => (typeof v === "number" ? `$${v.toFixed(4)}` : "—");

function SuiteListView({ suites }: { suites: readonly SuiteSummary[] }) {
  return (
    <div className="scenarios suites-page">
      <div className="toolbar">
        <h1>Suites</h1>
        <span className="count tabular-nums">{suites.length}</span>
      </div>
      {suites.length === 0 ? (
        <p className="empty pad">No suite runs found under the configured runs roots. Run a suite with overnight suite run to inspect arm leaderboards, confidence intervals, and per-case matrices here.</p>
      ) : (
        <div className="table-wrap">
          <Table>
            <TableHeader>
              <TableRow className="hover:bg-transparent">
                <TableHead>Suite</TableHead>
                <TableHead>Leader</TableHead>
                <TableHead>Baseline</TableHead>
                <TableHead className="text-right">Arms</TableHead>
                <TableHead className="text-right">Cases</TableHead>
                <TableHead className="text-right">Attempts</TableHead>
                <TableHead>Status</TableHead>
                <TableHead className="text-right">Updated</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {suites.map((suite) => (
                <TableRow key={suite.id} className="cursor-pointer" onClick={() => go(href.suite(suite.id))}>
                  <TableCell className="font-medium">
                    <a href={href.suite(suite.id)} className="link" onClick={(e) => e.stopPropagation()}>
                      {suite.suite_id}
                    </a>
                  </TableCell>
                  <TableCell>{suite.leader ?? "—"}</TableCell>
                  <TableCell>{suite.baseline_arm ?? "—"}</TableCell>
                  <TableCell className="text-right tabular-nums">{suite.arms}</TableCell>
                  <TableCell className="text-right tabular-nums">{suite.cases}</TableCell>
                  <TableCell className="text-right tabular-nums">{suite.attempts}</TableCell>
                  <TableCell>
                    <Badge variant={suite.complete ? "secondary" : "outline"}>{suite.complete ? "Complete" : "Partial"}</Badge>
                  </TableCell>
                  <TableCell className="text-right tabular-nums text-muted-foreground">{suite.modified.slice(0, 10)}</TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </div>
      )}
    </div>
  );
}

function SuiteDetailView({ id }: { id: string }) {
  const { data, error, reload } = useResource<SuiteDetail>(suitePath(id));
  if (error && !data) return <Unavailable what={`suite ${id}`} error={error} onRetry={reload} />;
  if (!data) return <p className="empty pad">Loading suite {id}…</p>;

  const { summary, report } = data;
  const caseIds = report.arms[0]?.cases.map((c) => c.case_id) ?? [];

  return (
    <div className="viewer suites-detail">
      <div className="pagehead">
        <Button variant="ghost" size="sm" onClick={() => go(href.suites())}>
          <Icon name="left" />
          Suites
        </Button>
        <h1 className="truncate">{report.suite_id}</h1>
        <Badge variant={report.complete ? "secondary" : "outline"}>{report.complete ? "Complete" : "Partial"}</Badge>
        <span className="meta tabular-nums">{report.cases} cases</span>
        <span className="meta tabular-nums">{report.attempts} attempts</span>
        <span className="grow" />
        <span className="meta mono truncate">{summary.path}</span>
      </div>

      <section className="pane mt-3">
        <h2 className="pane-title">Arm leaderboard</h2>
        <div className="table-wrap">
          <Table>
            <TableHeader>
              <TableRow className="hover:bg-transparent">
                <TableHead>Arm</TableHead>
                <TableHead className="text-right">Pass rate</TableHead>
                <TableHead className="text-right">95% CI</TableHead>
                <TableHead className="text-right">Crash-incl.</TableHead>
                <TableHead className="text-right">Score</TableHead>
                <TableHead className="text-right">Score CI</TableHead>
                <TableHead className="text-right">Passed</TableHead>
                <TableHead className="text-right">Failed</TableHead>
                <TableHead className="text-right">Invalid</TableHead>
                <TableHead className="text-right">Cost</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {report.arms.map((arm) => (
                <TableRow key={arm.arm_id}>
                  <TableCell className="font-medium">
                    <div className="flex items-center gap-2">
                      <span>{arm.arm_id}</span>
                      {report.leader === arm.arm_id && <Badge variant="secondary">Leader</Badge>}
                      {report.baseline_arm === arm.arm_id && <Badge variant="outline">Baseline</Badge>}
                    </div>
                  </TableCell>
                  <TableCell className="text-right tabular-nums">{pct(arm.mean)}</TableCell>
                  <TableCell className="text-right tabular-nums text-muted-foreground">{ci(arm.interval)}</TableCell>
                  <TableCell className="text-right tabular-nums">{pct(arm.crash_inclusive_mean)}</TableCell>
                  <TableCell className="text-right tabular-nums">{pct(arm.score)}</TableCell>
                  <TableCell className="text-right tabular-nums text-muted-foreground">{ci(arm.score_interval)}</TableCell>
                  <TableCell className="text-right tabular-nums text-pass">{arm.counts.passed}</TableCell>
                  <TableCell className="text-right tabular-nums text-fail">{arm.counts.failed + arm.counts.agent_failed}</TableCell>
                  <TableCell className="text-right tabular-nums text-muted-foreground">{arm.counts.invalid + arm.counts.error}</TableCell>
                  <TableCell className="text-right tabular-nums">{usd(arm.spend.cost_usd)}</TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </div>
      </section>

      {caseIds.length > 0 && (
        <section className="pane mt-3">
          <h2 className="pane-title">Case matrix</h2>
          <div className="table-wrap">
            <Table>
              <TableHeader>
                <TableRow className="hover:bg-transparent">
                  <TableHead>Case</TableHead>
                  {report.arms.map((arm) => (
                    <TableHead key={arm.arm_id} className="text-right">
                      {arm.arm_id}
                    </TableHead>
                  ))}
                </TableRow>
              </TableHeader>
              <TableBody>
                {caseIds.map((caseId) => (
                  <TableRow key={caseId}>
                    <TableCell className="font-medium mono">{caseId}</TableCell>
                    {report.arms.map((arm) => {
                      const row = arm.cases.find((c) => c.case_id === caseId);
                      const tone = !row || row.scored === 0 ? "text-muted-foreground" : row.passes === row.scored ? "text-pass" : row.passes === 0 ? "text-fail" : "text-foreground";
                      return (
                        <TableCell key={arm.arm_id} className={`text-right tabular-nums ${tone}`}>
                          {row ? `${row.passes}/${row.scored}` : "—"}
                        </TableCell>
                      );
                    })}
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </div>
        </section>
      )}
    </div>
  );
}

export function Suites({ suiteId }: { suiteId?: string }) {
  const { suites } = useCatalog();
  return suiteId ? <SuiteDetailView id={suiteId} /> : <SuiteListView suites={suites} />;
}
