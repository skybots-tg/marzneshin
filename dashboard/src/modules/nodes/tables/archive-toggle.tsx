import type { FC } from "react";
import { Archive } from "lucide-react";
import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { Button } from "@marzneshin/common/components";
import { fetch } from "@marzneshin/common/utils";
import { NodesQueryFetchKey } from "@marzneshin/modules/nodes";

interface ArchiveToggleProps {
    pressed: boolean;
    onPressedChange: (pressed: boolean) => void;
}

/**
 * Nodes dead for two weeks are put away by the panel itself and come back when
 * they answer. Out of the list, but one click away -- and no button at all
 * while the archive is empty.
 */
export const ArchiveToggle: FC<ArchiveToggleProps> = ({ pressed, onPressedChange }) => {
    const { t } = useTranslation();
    const { data: total = 0 } = useQuery({
        queryKey: [NodesQueryFetchKey, "archive-total"],
        queryFn: () =>
            fetch<{ total: number }>("/nodes", { query: { archived: "true", page: 1, size: 1 } })
                .then((page) => page.total),
    });

    if (!total && !pressed) return null;

    return (
        <Button
            variant={pressed ? "secondary" : "outline"}
            className="mr-2"
            aria-pressed={pressed}
            aria-label={t("page.nodes.archive.title", { total })}
            title={t("page.nodes.archive.desc")}
            onClick={() => onPressedChange(!pressed)}
        >
            <Archive className="size-4 mr-2" />
            {/* Three full buttons do not fit a phone. */}
            <span className="md:hidden">{total}</span>
            <span className="hidden md:inline">{t("page.nodes.archive.title", { total })}</span>
        </Button>
    );
};
