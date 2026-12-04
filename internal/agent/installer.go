package agent

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"os"
	"time"

	api "github.com/VXAnvil/cluster-api-provider-vxnip/api/v1alpha1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/client-go/util/retry"
	"sigs.k8s.io/controller-runtime/pkg/client"
)

var (
	errInviteExpired  = errors.New("invitation expired")
	errInviteUsed     = errors.New("invitation already used")
	errInviteIdentity = errors.New("machine identity differs")
	errInviteExisting = errors.New("unscoped invitation cannot adopt an existing host")
)

// bindInvitation reserves a previously unbound invite to the first local
// identity. A download can outlast the initial invitation TTL: the same
// identity/credential may resume its reserved installation for two hours.
func (s *Server) bindInvitation(ctx context.Context, invitation string, body report) error {
	return retry.RetryOnConflict(retry.DefaultRetry, func() error {
		var invite corev1.Secret
		key := client.ObjectKey{Namespace: s.Namespace, Name: "vxnip-invite-" + digest([]byte(invitation))[:40]}
		if err := s.Get(ctx, key, &invite); err != nil {
			return err
		}
		id, credential := body.Hardware.ID, digest([]byte(body.Credential))
		bound := string(invite.Data["credentialHash"])
		if bound == "" && len(invite.Data["machineID"]) == 0 {
			var existing api.VXNIPHost
			err := s.Get(ctx, client.ObjectKey{Name: "host-" + id[:32]}, &existing)
			if err == nil {
				return errInviteExisting
			}
			if !apierrors.IsNotFound(err) {
				return err
			}
		}
		if expected := string(invite.Data["machineID"]); expected != "" && expected != id {
			return errInviteIdentity
		}
		if bound != "" && bound != credential {
			return errInviteUsed
		}
		expiration := string(invite.Data["expires"])
		if bound != "" && len(invite.Data["reservedUntil"]) != 0 {
			expiration = string(invite.Data["reservedUntil"])
		}
		expires, err := time.Parse(time.RFC3339, expiration)
		if err != nil || time.Now().After(expires) {
			return errInviteExpired
		}
		if bound == "" {
			invite.Data["machineID"], invite.Data["credentialHash"] = []byte(id), []byte(credential)
			invite.Data["reservedUntil"] = []byte(time.Now().Add(2 * time.Hour).UTC().Format(time.RFC3339))
			return s.Update(ctx, &invite)
		}
		return nil
	})
}

func (s *Server) bootstrap(w http.ResponseWriter, r *http.Request) {
	body, err := decode(w, r)
	if err != nil || !validCredential(body.Credential) || !validCredential(token(r)) {
		http.Error(w, "invalid installation request", http.StatusBadRequest)
		return
	}
	data, err := os.ReadFile(s.InstallerBundle)
	if err != nil || len(data) == 0 || len(data) > 4*1024*1024 {
		http.Error(w, "node installer is not configured on this manager", http.StatusServiceUnavailable)
		return
	}
	if err := s.bindInvitation(r.Context(), token(r), body); err != nil {
		status, reason := http.StatusForbidden, "InvalidInvitation"
		switch {
		case errors.Is(err, errInviteExpired):
			reason = "InvitationExpired"
		case errors.Is(err, errInviteUsed), errors.Is(err, errInviteIdentity):
			reason = "InvitationUsed"
		case errors.Is(err, errInviteExisting):
			reason = "ExistingHost"
		case !apierrors.IsNotFound(err):
			status, reason = http.StatusServiceUnavailable, "ManagerUnavailable"
		}
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(status)
		_ = json.NewEncoder(w).Encode(map[string]string{"reason": reason})
		return
	}
	respond(w, map[string]any{"schema": 1, "bundlePath": "/v1/agent/installer-bundle", "bundleSHA256": digest(data), "bundleSize": len(data), "sessionSeconds": 7200})
}

func validCredential(value string) bool {
	if len(value) != 64 {
		return false
	}
	for _, c := range value {
		if !(c >= '0' && c <= '9' || c >= 'a' && c <= 'f') {
			return false
		}
	}
	return true
}

func (s *Server) installerBundle(w http.ResponseWriter, r *http.Request) {
	data, err := os.ReadFile(s.InstallerBundle)
	if err != nil || len(data) == 0 || len(data) > 4*1024*1024 {
		http.NotFound(w, r)
		return
	}
	w.Header().Set("Content-Type", "application/gzip")
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("ETag", `"`+digest(data)+`"`)
	_, _ = w.Write(data)
}
