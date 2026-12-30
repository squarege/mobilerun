import React, { useEffect, useMemo, useState } from "react";
import type {
  TrialProfileOption,
  WorkflowDetail,
  WorkflowTrialSpec,
} from "../types";
import { Dialog, Disclosure, Field, Icon, Segmented } from "./ui";

export interface TrialLaunchOptions {
  profile_source?: string | null;
  profile_id?: string | null;
  params?: Record<string, string>;
  on_divergence?: "stop" | "recover";
}

const TRIAL_DIVERGENCE_OPTIONS = [
  { value: "recover", label: "尝试恢复", title: "recover：页面偏离预期时由恢复 Agent 尝试回到正轨" },
  { value: "stop", label: "立即停止", title: "stop：页面偏离预期时立刻停止，优先速度与安全" },
];

interface TrialDialogProps {
  workflow: WorkflowDetail;
  device: string;
  busy: boolean;
  profilesBySource: Record<string, TrialProfileOption[]>;
  profilesLoading: boolean;
  onRefreshProfiles: () => void;
  onClose: () => void;
  onStart: (options: TrialLaunchOptions) => void;
}

const PROFILE_STORAGE_PREFIX = "mobilerun_studio_trial_profile:";

const PROFILE_SOURCE_META: Record<string, { label: string; emptyHint: string }> = {
  broker_profiles: {
    label: "券商档案",
    emptyHint: "未检测到本地 config/broker_profiles.yaml 档案，可在下方手动填写参数。",
  },
};

function fallbackTrialSpec(workflow: WorkflowDetail): WorkflowTrialSpec {
  return {
    profile_source: workflow.capabilities.includes("broker_inspection") ? "broker_profiles" : null,
    parameters: Object.entries(workflow.parameters || {}).map(([name, raw]) => {
      const spec = raw && typeof raw === "object" ? (raw as Record<string, unknown>) : {};
      const label =
        typeof spec.label === "string"
          ? spec.label.trim()
          : typeof spec.title === "string"
            ? spec.title.trim()
            : "";
      const description =
        typeof spec.description === "string"
          ? spec.description.trim()
          : typeof spec.note === "string"
            ? spec.note.trim()
            : typeof spec.hint === "string"
              ? spec.hint.trim()
              : "";
      return {
        name,
        label,
        description,
        required: Boolean(spec.required),
        default: spec.default != null ? String(spec.default) : null,
        sensitive: /secret|password|token|key/i.test(name),
        from_template: false,
        from_schema: true,
      };
    }),
  };
}

function readStoredProfile(source: string | null): string {
  if (!source) return "";
  try {
    return window.localStorage.getItem(`${PROFILE_STORAGE_PREFIX}${source}`) || "";
  } catch {
    return "";
  }
}

function writeStoredProfile(source: string | null, profileId: string): void {
  if (!source) return;
  try {
    if (profileId) {
      window.localStorage.setItem(`${PROFILE_STORAGE_PREFIX}${source}`, profileId);
    } else {
      window.localStorage.removeItem(`${PROFILE_STORAGE_PREFIX}${source}`);
    }
  } catch {
    // ignore storage errors
  }
}

export const TrialDialog: React.FC<TrialDialogProps> = ({
  workflow,
  device,
  busy,
  profilesBySource,
  profilesLoading,
  onRefreshProfiles,
  onClose,
  onStart,
}) => {
  const spec = useMemo(
    () => workflow.trial_spec ?? fallbackTrialSpec(workflow),
    [workflow]
  );
  const profileSource = spec.profile_source;
  const availableProfiles = useMemo(
    () => (profileSource ? profilesBySource[profileSource] ?? [] : []),
    [profileSource, profilesBySource]
  );

  const [profileId, setProfileId] = useState<string>(() => {
    const stored = readStoredProfile(profileSource);
    if (stored && availableProfiles.some((item) => item.id === stored)) return stored;
    if (availableProfiles.length === 1) return availableProfiles[0].id;
    return "";
  });
  const [onDivergence, setOnDivergence] = useState<"stop" | "recover">(() =>
    workflow.policy?.on_divergence === "recover" ? "recover" : "stop"
  );
  const [paramValues, setParamValues] = useState<Record<string, string>>(() => {
    const initial: Record<string, string> = {};
    for (const param of spec.parameters) {
      if (param.default != null) {
        initial[param.name] = param.default;
      }
    }
    return initial;
  });

  useEffect(() => {
    if (!profileSource || !availableProfiles.length) return;
    setProfileId((prev) => {
      if (prev && availableProfiles.some((item) => item.id === prev)) return prev;
      const stored = readStoredProfile(profileSource);
      if (stored && availableProfiles.some((item) => item.id === stored)) return stored;
      if (availableProfiles.length === 1) return availableProfiles[0].id;
      return prev;
    });
  }, [profileSource, availableProfiles]);

  const selectedProfile = useMemo(
    () => availableProfiles.find((item) => item.id === profileId) ?? null,
    [availableProfiles, profileId]
  );

  const profileProvidedKeys = useMemo(
    () => new Set(selectedProfile?.provided_keys ?? []),
    [selectedProfile]
  );

  const missingRequired = useMemo(() => {
    return spec.parameters
      .filter((param) => {
        if (!param.required) return false;
        const explicit = (paramValues[param.name] ?? "").trim();
        if (explicit) return false;
        if (profileProvidedKeys.has(param.name)) return false;
        if (param.default && param.default.trim()) return false;
        return true;
      })
      .map((param) => (param.label ? `${param.label} (${param.name})` : param.name));
  }, [spec.parameters, paramValues, profileProvidedKeys]);

  const canSubmit = !busy && missingRequired.length === 0;

  const sourceMeta = (profileSource && PROFILE_SOURCE_META[profileSource]) || {
    label: "配置档案",
    emptyHint: "未检测到可用配置档案，可在下方手动填写参数。",
  };

  const handleProfileChange = (nextId: string) => {
    setProfileId(nextId);
    writeStoredProfile(profileSource, nextId);
  };

  const handleSubmit = () => {
    if (!canSubmit) return;
    const cleanedParams: Record<string, string> = {};
    for (const [key, value] of Object.entries(paramValues)) {
      const trimmed = value.trim();
      if (trimmed !== "") {
        cleanedParams[key] = trimmed;
      }
    }
    onStart({
      profile_source: profileId ? profileSource : null,
      profile_id: profileId || null,
      params: cleanedParams,
      on_divergence: onDivergence,
    });
  };

  const paramInputs = spec.parameters.map((param) => {
    const provided = profileProvidedKeys.has(param.name);
    const preview = selectedProfile?.params[param.name];
    const label = param.label?.trim() || param.name;
    const id = `trial-param-${param.name}`;
    return (
      <Field
        key={param.name}
        htmlFor={id}
        label={
          <span title={param.name}>
            {label}
            {param.required && !provided && !param.default && <span className="fld-required">必填</span>}
          </span>
        }
        hint={param.description?.trim()}
      >
        {param.sensitive && provided ? (
          <p className="muted-text">由服务端从本机凭证库读取，不在这里显示</p>
        ) : (
          <input
            id={id}
            type="text"
            className="inp"
            value={paramValues[param.name] ?? ""}
            placeholder={
              preview ? `档案值：${preview}` : param.default ? `默认：${param.default}` : param.sensitive ? "凭证引用 ID" : undefined
            }
            onChange={(e) => setParamValues((prev) => ({ ...prev, [param.name]: e.target.value }))}
          />
        )}
      </Field>
    );
  });

  return (
    <Dialog
      title="试跑参数"
      description={
        <>
          {workflow.name} · v{workflow.version} · {device}
        </>
      }
      width={500}
      onClose={onClose}
      footer={
        <>
          <button type="button" className="btn btn-ghost" onClick={onClose}>
            取消
          </button>
          <button
            type="button"
            className="btn btn-primary"
            disabled={!canSubmit}
            onClick={handleSubmit}
          >
            开始试跑
          </button>
        </>
      }
    >
      <Field
        label="页面偏离时"
        hint="recover：由恢复 Agent 尝试回到正轨；stop：立即停止"
      >
        <Segmented
          ariaLabel="试跑：页面偏离时"
          value={onDivergence}
          options={TRIAL_DIVERGENCE_OPTIONS}
          onChange={(v) => setOnDivergence(v as "stop" | "recover")}
        />
      </Field>

      {profileSource && (
        <Field
          label={sourceMeta.label}
          htmlFor="trial-profile-select"
          hint={!availableProfiles.length ? (profilesLoading ? "正在加载配置档案…" : sourceMeta.emptyHint) : undefined}
        >
          <div className="inline-row">
            <select
              id="trial-profile-select"
              className="inp"
              value={profileId}
              disabled={!availableProfiles.length}
              onChange={(e) => handleProfileChange(e.target.value)}
            >
              <option value="">选择{sourceMeta.label}</option>
              {availableProfiles.map((item) => (
                <option key={item.id} value={item.id}>
                  {item.label}{item.detail ? ` · ${item.detail}` : ""}
                </option>
              ))}
            </select>
            <button type="button" className="icon-btn" aria-label="刷新档案" title="刷新档案" disabled={profilesLoading} onClick={onRefreshProfiles}>
              <Icon name="refresh" size={15} />
            </button>
          </div>
        </Field>
      )}

      {spec.parameters.length > 0 &&
        (!profileSource || !availableProfiles.length ? (
          paramInputs
        ) : selectedProfile ? (
          <Disclosure label="临时覆盖参数" open={missingRequired.length > 0}>
            {paramInputs}
          </Disclosure>
        ) : null)}

      {missingRequired.length > 0 && (
        <p className="muted-text">
          {profileSource && !selectedProfile && availableProfiles.length > 0
            ? `请先选择${sourceMeta.label}`
            : `尚缺必填参数：${missingRequired.join("、")}`}
        </p>
      )}
    </Dialog>
  );
};
