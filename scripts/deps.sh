#!/usr/bin/env bash
set -euo pipefail

root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
deps="$root/.deps"
mkdir -p -- "$deps"
staging=""
trap 'if [[ -n "$staging" ]]; then rm -rf -- "$staging"; fi' EXIT

while read -r name url revision; do
    target="$deps/$name"
    existing=false
    pinned=""
    if [[ -e "$target" || -L "$target" ]]; then
        if [[ -L "$target" || ! -d "$target/.git" || -L "$target/.git" ]] ||
            ! head="$(git -C "$target" rev-parse --verify HEAD 2>/dev/null)"; then
            printf '%s 已存在，但不是可更新的依赖仓库。\n' "$target" >&2
            exit 1
        fi
        existing=true
        changes="$(GIT_OPTIONAL_LOCKS=0 git -C "$target" status --porcelain --untracked-files=all)"
        if [[ -n "$changes" ]]; then
            printf '%s 有未提交的改动，停止准备依赖（锁定提交 %s）。\n' "$target" "$revision" >&2
            exit 1
        fi
        pinned="$(git -C "$target" rev-parse --verify "$revision^{commit}" 2>/dev/null)" || pinned=""
        if [[ "$head" == "$pinned" ]]; then
            printf '跳过 %s（已在 %s）\n' "$name" "$revision"
            continue
        fi
    fi

    source="$url"
    if [[ -z "$pinned" && -n "${SUPPORT_DEPS_SOURCE:-}" ]]; then
        source="$SUPPORT_DEPS_SOURCE/$name"
        if [[ ! -d "$source" ]]; then
            printf '找不到本地依赖：%s\n' "$source" >&2
            exit 1
        fi
        source="$(cd -- "$source" && pwd -P)"
    fi
    if "$existing"; then
        if [[ -z "$pinned" ]]; then
            if [[ -n "${SUPPORT_DEPS_SOURCE:-}" ]]; then
                source_commit="$(git -C "$source" rev-parse --verify "$revision^{commit}")"
                git -C "$target" fetch --no-tags -- "$source" "$source_commit"
            else
                git -C "$target" fetch --no-tags -- "$source" \
                    '+refs/heads/*:refs/deps/heads/*' '+refs/tags/*:refs/deps/tags/*'
            fi
            pinned="$(git -C "$target" rev-parse --verify "$revision^{commit}")"
        fi
        git -C "$target" checkout --detach --no-overwrite-ignore "$pinned"
        printf '已更新 %s（%s）\n' "$name" "$revision"
        continue
    fi

    staging="$(mktemp -d "$deps/.install.XXXXXX")"
    git clone --no-hardlinks --no-checkout -- "$source" "$staging/repo"
    git -C "$staging/repo" checkout --detach "$revision"
    mv -- "$staging/repo" "$target"
    rmdir -- "$staging"
    staging=""
    printf '已准备 %s（%s）\n' "$name" "$revision"
done < "$root/deps.lock"
