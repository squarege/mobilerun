import React, { useEffect, useMemo, useState } from "react";
import type {
  TrialProfileOption,
  WorkflowDetail,
  WorkflowTrialSpec,
} from "../types";
import { Dialog, Icon } from "./ui";

export interface TrialLaunchOptions {
  profile_source?: string | null;
  profile_id?: string | null;
  params?: Record<string, string>;
}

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
  const [paramValues, setParamValues] = useState<Record<string, string>>(() => {
    const initial: Record<string, string> = {};
    for (const param of spec.parameters) {
      if (param.default != null) {
        initial[param.name] = param.default;
      }
    }
    return initial;
  });
  const [showAdvancedParams, setShowAdvancedParams] = useState<boolean>(!profileSource);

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

  const shouldShowParamInputs =
    spec.parameters.length > 0 &&
    (showAdvancedParams ||
      !profileSource ||
      availableProfiles.length === 0 ||
      (Boolean(selectedProfile) && missingRequired.length > 0));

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
    });
  };

  return (
    <Dialog
      title="试跑参数"
      description={
        <>
          {workflow.name} · v{workflow.version} · <span className="mono">{device}</span>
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
            <Icon name="play" size={13} /> 开始试跑
          </button>
        </>
      }
    >
      {profileSource && (
        <div className="trial-section">
          <div className="trial-section-head">
            <label className="fld-label" htmlFor="trial-profile-select">
              {sourceMeta.label}
            </label>
            <button
              type="button"
              className="btn btn-ghost btn-sm"
              disabled={profilesLoading}
              onClick={onRefreshProfiles}
            >
              <Icon name="refresh" size={12} /> {profilesLoading ? "刷新中…" : "刷新"}
            </button>
          </div>
          {availableProfiles.length > 0 ? (
            <>
              <select
                id="trial-profile-select"
                className="inp"
                value={profileId}
                onChange={(e) => handleProfileChange(e.target.value)}
              >
                <option value="">请选择{sourceMeta.label}…</option>
                {availableProfiles.map((item) => (
                  <option key={item.id} value={item.id}>
                    {item.label} ({item.id}){item.detail ? ` · ${item.detail}` : ""}
                  </option>
                ))}
              </select>
              {selectedProfile && spec.parameters.length > 0 && (
                <div className="trial-profile-summary">
                  <span>已自动关联 {spec.parameters.length} 项参数</span>
                  <button
                    type="button"
                    className="trial-link-btn"
                    onClick={() => setShowAdvancedParams((v) => !v)}
                  >
                    {showAdvancedParams ? "收起参数覆盖" : "临时覆盖参数"}
                  </button>
                </div>
              )}
            </>
          ) : (
            <div className="fld-hint">
              {profilesLoading ? "正在加载配置档案…" : sourceMeta.emptyHint}
            </div>
          )}
        </div>
      )}

      {shouldShowParamInputs && (
        <div className="trial-section trial-params-box">
          <div className="trial-section-head">
            <span className="fld-label">
              {profileSource && selectedProfile ? "临时覆盖参数（留空用档案值）" : "运行参数"}
            </span>
            <span className="muted" style={{ fontSize: 11.5 }}>
              共 {spec.parameters.length} 项
            </span>
          </div>
          <div className="trial-param-grid">
            {spec.parameters.map((param) => {
              const providedByProfile = profileProvidedKeys.has(param.name);
              const profilePreview = selectedProfile?.params[param.name];
              const displayLabel = param.label?.trim() || "";
              const displayDesc = param.description?.trim() || "";
              return (
                <div key={param.name} className="trial-param-row">
                  <label className="trial-param-label" htmlFor={`trial-param-${param.name}`}>
                    {displayLabel ? (
                      <>
                        <span className="trial-param-title">{displayLabel}</span>
                        <code className="trial-param-key">{param.name}</code>
                      </>
                    ) : (
                      <span className="mono trial-param-title">{param.name}</span>
                    )}
                    {param.required && !providedByProfile && !param.default && (
                      <span className="trial-req">*</span>
                    )}
                  </label>
                  {displayDesc && <div className="trial-param-desc">{displayDesc}</div>}
                  {param.sensitive && providedByProfile ? (
                    <div className="trial-secret-pill">
                      <Icon name="shield" size={12} /> 服务端安全注入
                    </div>
                  ) : (
                    <input
                      id={`trial-param-${param.name}`}
                      type="text"
                      className="inp mono"
                      value={paramValues[param.name] ?? ""}
                      placeholder={
                        profilePreview
                          ? `档案默认：${profilePreview}`
                          : param.default
                            ? `默认：${param.default}`
                            : param.sensitive
                              ? "输入凭证引用 ID"
                              : `填写${displayLabel || param.name}`
                      }
                      onChange={(e) =>
                        setParamValues((prev) => ({ ...prev, [param.name]: e.target.value }))
                      }
                    />
                  )}
                </div>
              );
            })}
          </div>
        </div>
      )}

      {missingRequired.length > 0 && (
        <div className="trial-missing-hint">
          {profileSource && !selectedProfile && availableProfiles.length > 0
            ? `请先选择${sourceMeta.label}`
            : `尚缺必填参数：${missingRequired.join("、")}`}
        </div>
      )}
    </Dialog>
  );
};
